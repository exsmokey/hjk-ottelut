import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import requests
from icalendar import Calendar

CLUB_ID = "65"  # HJK:n julkinen seuratunnus Palloliiton tulospalvelussa
OUTPUT_FILE = "matches.json"
HELSINKI_TZ = ZoneInfo("Europe/Helsinki")

# Lisää tähän seurattavien joukkueiden MyClub .ics-osoitteet.
# Voit lisätä listaan yhden tai useamman joukkueen.
MYCLUB_FEEDS = [
    # Esimerkki:
    # {
    #     "url": "https://hjk.myclub.fi/flow/events/public.ics?...",
    #     "category": "P14",
    #     "team_name": "HJK P14 Akatemia",
    # },
]

# Vaihtoehtoisesti voit tallentaa yksityisen MyClub-linkin GitHub Secretsiin
# nimellä MYCLUB_ICS_URL (muodossa "P14|HJK P14|https://..."), jolloin osoite ei näy koodissa.
ENV_MYCLUB = os.environ.get("MYCLUB_ICS_URL", "").strip()
if ENV_MYCLUB:
    for entry in ENV_MYCLUB.split(";"):
        parts = [p.strip() for p in entry.split("|")]
        if len(parts) == 3:
            MYCLUB_FEEDS.append({"category": parts[0], "team_name": parts[1], "url": parts[2]})

JUNIOR_CATEGORY_RE = re.compile(
    r"^([PT]\d{1,2}|[PT]20\d{2}|[AB]-?(pojat|tytöt|juniorit)|U1[0-9])\b",
    re.IGNORECASE,
)

# Sanat, joilla MyClub-tapahtuma tunnistetaan otteluksi eikä tavallisiksi treeneiksi
MATCH_INCLUDE_KEYWORDS = (
    "harjoituspeli",
    "harjoitusottelu",
    "harkkapeli",
    "ottelu",
    "pelitapahtuma",
    "turnaus",
    "cup",
    " vs ",
    " vs. ",
    " - ",
    " – ",
)

MATCH_EXCLUDE_KEYWORDS = (
    "harjoitukset",
    "treenit",
    "joukkueharjoitus",
    "fysiikka",
    "vanhempainilta",
    "palaveri",
    "kuvaus",
)


def is_junior_match(match: dict) -> bool:
    category = (match.get("category_name") or "").strip()
    competition = (match.get("competition_name") or "").strip()
    if any(word in competition.lower() for word in ["ikämi", "harraste", "liiga", "ykkösliiga", "kakkonen"]):
        if not JUNIOR_CATEGORY_RE.match(category):
            return False
    return bool(JUNIOR_CATEGORY_RE.match(category))


def load_previous_matches(filepath: str) -> dict:
    if not os.path.exists(filepath):
        return {}
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
            return {str(m["match_id"]): m for m in data.get("matches", [])}
    except (json.JSONDecodeError, KeyError):
        return {}


def fetch_without_api_key(date_from: str, date_to: str) -> list:
    url = "https://spl.torneopal.fi/taso/rest/getMatches"
    params = {
        "club_id": CLUB_ID,
        "date_from": date_from,
        "date_to": date_to,
    }
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://tulospalvelu.palloliitto.fi/",
        "Origin": "https://tulospalvelu.palloliitto.fi",
    }
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=15)
        if resp.status_code == 200:
            data = resp.json()
            matches = data.get("matches")
            if isinstance(matches, list) and len(matches) > 0:
                print(f"Palloliitto (suora haku): {len(matches)} ottelua.")
                return matches
    except Exception as exc:
        print(f"Suora haku ei palauttanut dataa ({exc}), siirrytään selainhakuun...")
    return []


def fetch_via_headless_browser() -> list:
    from playwright.sync_api import sync_playwright

    captured_matches = []
    target_url = f"https://tulospalvelu.palloliitto.fi/club/{CLUB_ID}/matches"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        )
        page = context.new_page()

        def handle_response(response):
            if "json" in response.headers.get("content-type", "").lower():
                try:
                    payload = response.json()
                    if isinstance(payload, dict) and isinstance(payload.get("matches"), list):
                        captured_matches.extend(payload["matches"])
                except Exception:
                    pass

        page.on("response", handle_response)
        page.goto(target_url, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(3000)
        browser.close()

    unique = {}
    for m in captured_matches:
        mid = str(m.get("match_id") or "")
        if mid:
            unique[mid] = m
    print(f"Palloliitto (selainhaku): {len(unique)} ottelua.")
    return list(unique.values())


def parse_teams_from_summary(summary: str, default_team: str) -> tuple[str, str]:
    """Erottaa koti- ja vierasjoukkueen MyClub-tapahtuman otsikosta."""
    cleaned = re.sub(
        r"^(harjoituspeli|harjoitusottelu|harkkapeli|ottelu|peli)\s*[:\-–]\s*",
        "",
        summary.strip(),
        flags=re.IGNORECASE,
    )

    for sep in [" – ", " - ", " vs. ", " vs ", " VS "]:
        if sep in cleaned:
            left, right = cleaned.split(sep, 1)
            return left.strip(), right.strip()

    if cleaned.lower().startswith("vs ") or cleaned.lower().startswith("vs. "):
        opponent = re.sub(r"^vs\.?\s+", "", cleaned, flags=re.IGNORECASE).strip()
        return default_team, opponent

    return default_team, cleaned


def is_myclub_match_event(summary: str) -> bool:
    lower = f" {summary.lower()} "
    if any(bad in lower for bad in MATCH_EXCLUDE_KEYWORDS):
        # Sallitaan silti, jos otsikossa on selkeä pelisana (esim. "Harjoituspeli, ei treenejä")
        if not any(good in lower for good in ["harjoituspeli", "harjoitusottelu", "harkkapeli", " vs "]):
            return False
    return any(good in lower for good in MATCH_INCLUDE_KEYWORDS)


def fetch_myclub_matches(date_from: str, date_to: str) -> list:
    """Hakee harjoitusottelut määritellyistä MyClub .ics-syötteistä."""
    results = []
    for feed in MYCLUB_FEEDS:
        url = (feed.get("url") or "").strip()
        if not url or not url.startswith("http"):
            continue

        category = feed.get("category", "Juniorit").strip()
        default_team = feed.get("team_name", f"HJK {category}").strip()

        try:
            resp = requests.get(url, timeout=15)
            resp.raise_for_status()
            cal = Calendar.from_ical(resp.content)
        except Exception as exc:
            print(f"Virhe haettaessa MyClub-kalenteria ({category}): {exc}")
            continue

        count_for_feed = 0
        for component in cal.walk():
            if component.name != "VEVENT":
                continue

            summary = str(component.get("summary") or "").strip()
            if not summary or not is_myclub_match_event(summary):
                continue

            dtstart_prop = component.get("dtstart")
            if not dtstart_prop:
                continue

            dt_val = dtstart_prop.dt
            if isinstance(dt_val, datetime):
                if dt_val.tzinfo is None:
                    dt_local = dt_val.replace(tzinfo=HELSINKI_TZ)
                else:
                    dt_local = dt_val.astimezone(HELSINKI_TZ)
                date_str = dt_local.strftime("%Y-%m-%d")
                time_str = dt_local.strftime("%H:%M")
            elif isinstance(dt_val, date):
                date_str = dt_val.strftime("%Y-%m-%d")
                time_str = ""
            else:
                continue

            if date_str < date_from or date_str > date_to:
                continue

            uid = str(component.get("uid") or f"{date_str}_{time_str}_{summary}")
            safe_uid = re.sub(r"[^a-zA-Z0-9_-]", "", uid)[:60]
            location = str(component.get("location") or "").strip() or "Kenttä avoin"
            home_team, away_team = parse_teams_from_summary(summary, default_team)

            results.append({
                "match_id": f"myclub_{safe_uid}",
                "date": date_str,
                "time": time_str,
                "category": category,
                "competition": "Harjoitusottelu (MyClub)",
                "home": home_team,
                "away": away_team,
                "venue": location,
                "city": "",
            })
            count_for_feed += 1

        print(f"MyClub ({category}): {count_for_feed} ottelua.")

    return results


def is_duplicate_of_official(myclub_game: dict, official_games: list) -> bool:
    """Tarkistaa, onko MyClub-ottelu jo mukana Palloliiton virallisissa otteluissa."""
    ignore_words = {"hjk", "akatemia", "sininen", "valkoinen", "edustus", "peli", "ottelu", "ry", "fc"}
    mc_words = {
        w for w in re.findall(r"[a-zåäö0-9]{3,}", f"{myclub_game['home']} {myclub_game['away']}".lower())
        if w not in ignore_words
    }

    for off in official_games:
        if off["date"] != myclub_game["date"]:
            continue
        if off["category"].lower() != myclub_game["category"].lower():
            continue

        off_words = {
            w for w in re.findall(r"[a-zåäö0-9]{3,}", f"{off['home']} {off['away']}".lower())
            if w not in ignore_words
        }
        # Jos sama päivä, sama ikäluokka ja vastustajan nimessä sama sana -> sama ottelu
        if mc_words and off_words and (mc_words & off_words):
            return True

    return False


def apply_change_tracking(match: dict, previous: dict, now_iso: str) -> dict:
    match_id = match["match_id"]
    prev = previous.get(match_id)
    changed_at = prev.get("changed_at") if prev else None
    change_note = prev.get("change_note") if prev else None

    if prev:
        diffs = []
        if prev.get("date") != match["date"] or prev.get("time") != match["time"]:
            diffs.append(f"Aiempi aika: {prev.get('date')} {prev.get('time')}")
        if prev.get("venue") != match["venue"]:
            diffs.append(f"Aiempi kenttä: {prev.get('venue')}")
        if diffs:
            changed_at = now_iso
            change_note = " | ".join(diffs)

    is_recently_changed = False
    if changed_at:
        changed_dt = datetime.fromisoformat(changed_at)
        if datetime.now(timezone.utc) - changed_dt < timedelta(hours=72):
            is_recently_changed = True
        else:
            changed_at = None
            change_note = None

    match["is_hjk_home"] = "hjk" in match["home"].lower()
    match["changed"] = is_recently_changed
    match["changed_at"] = changed_at
    match["change_note"] = change_note
    return match


def build_schedule():
    today = datetime.now(HELSINKI_TZ).strftime("%Y-%m-%d")
    end_date = (datetime.now(HELSINKI_TZ) + timedelta(days=60)).strftime("%Y-%m-%d")

    raw_matches = fetch_without_api_key(today, end_date)
    if not raw_matches:
        raw_matches = fetch_via_headless_browser()

    previous = load_previous_matches(OUTPUT_FILE)
    now_iso = datetime.now(timezone.utc).isoformat()
    processed = []
    seen_ids = set()

    # 1. Käsittele Palloliiton viralliset ottelut
    for m in raw_matches:
        if not is_junior_match(m):
            continue

        match_id = str(m.get("match_id") or "")
        if not match_id or match_id in seen_ids:
            continue
        seen_ids.add(match_id)

        date_str = m.get("date") or ""
        if date_str and (date_str < today or date_str > end_date):
            continue

        item = {
            "match_id": match_id,
            "date": date_str,
            "time": (m.get("time") or "")[:5],
            "category": (m.get("category_name") or "Muu").strip(),
            "competition": (m.get("competition_name") or "").strip(),
            "home": (m.get("team_A_name") or "").strip(),
            "away": (m.get("team_B_name") or "").strip(),
            "venue": m.get("venue_name") or "Kenttä avoin",
            "city": m.get("venue_city_name") or "",
        }
        processed.append(apply_change_tracking(item, previous, now_iso))

    # 2. Yhdistä MyClubin harjoitusottelut
    myclub_games = fetch_myclub_matches(today, end_date)
    for mc in myclub_games:
        if mc["match_id"] in seen_ids:
            continue
        if is_duplicate_of_official(mc, processed):
            continue
        seen_ids.add(mc["match_id"])
        processed.append(apply_change_tracking(mc, previous, now_iso))

    processed.sort(key=lambda x: (x["date"], x["time"] or "99:99", x["category"]))

    payload = {
        "updated_at": now_iso,
        "count": len(processed),
        "matches": processed,
    }

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    build_schedule()
