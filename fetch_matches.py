import json
import os
import re
from datetime import datetime, timedelta, timezone
import requests

CLUB_ID = "65"  # HJK:n julkinen seuratunnus Palloliiton tulospalvelussa
OUTPUT_FILE = "matches.json"

JUNIOR_CATEGORY_RE = re.compile(
    r"^([PT]\d{1,2}|[PT]20\d{2}|[AB]-?(pojat|tytöt|juniorit)|U1[0-9])\b",
    re.IGNORECASE,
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
    """Yrittää hakea ottelut suoraan ilman API-avainta Referer-otsikolla."""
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
                print(f"Suora haku onnistui: {len(matches)} ottelua.")
                return matches
    except Exception as exc:
        print(f"Suora haku ilman avainta ei palauttanut dataa ({exc}), siirrytään selainhakuun...")
    return []


def fetch_via_headless_browser() -> list:
    """Avaa Tulospalvelun taustaselaimessa ja sieppaa sivun lataaman JSON-datan."""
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

    # Poista mahdolliset kaksoiskappaleet match_id:n perusteella
    unique = {}
    for m in captured_matches:
        mid = str(m.get("match_id") or "")
        if mid:
            unique[mid] = m
    print(f"Selainhaku onnistui: {len(unique)} ottelua.")
    return list(unique.values())


def build_schedule():
    today = datetime.now().strftime("%Y-%m-%d")
    end_date = (datetime.now() + timedelta(days=60)).strftime("%Y-%m-%d")

    raw_matches = fetch_without_api_key(today, end_date)
    if not raw_matches:
        raw_matches = fetch_via_headless_browser()

    previous = load_previous_matches(OUTPUT_FILE)
    now_iso = datetime.now(timezone.utc).isoformat()
    processed = []
    seen_ids = set()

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

        time_str = (m.get("time") or "")[:5]
        venue_name = m.get("venue_name") or "Kenttä avoin"
        venue_city = m.get("venue_city_name") or ""
        home_team = m.get("team_A_name") or ""
        away_team = m.get("team_B_name") or ""

        prev = previous.get(match_id)
        changed_at = prev.get("changed_at") if prev else None
        change_note = prev.get("change_note") if prev else None

        if prev:
            diffs = []
            if prev.get("date") != date_str or prev.get("time") != time_str:
                diffs.append(f"Aiempi aika: {prev.get('date')} {prev.get('time')}")
            if prev.get("venue") != venue_name:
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

        processed.append({
            "match_id": match_id,
            "date": date_str,
            "time": time_str,
            "category": (m.get("category_name") or "Muu").strip(),
            "competition": (m.get("competition_name") or "").strip(),
            "home": home_team,
            "away": away_team,
            "is_hjk_home": "hjk" in home_team.lower(),
            "venue": venue_name,
            "city": venue_city,
            "changed": is_recently_changed,
            "changed_at": changed_at,
            "change_note": change_note,
        })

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
