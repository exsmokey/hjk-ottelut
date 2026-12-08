#!/usr/bin/env python3
"""Fetch Torneopal fixtures/results and write the website's matches.json.

Configuration (environment variables):
  PALLOLIITTO_CLUB_IDS   Comma-separated club IDs (default: 10061).
  PALLOLIITTO_API_KEY    Optional Torneopal API key.
  PALLOLIITTO_DATE_FROM  Start date, YYYY-MM-DD (default: 365 days ago).
  PALLOLIITTO_DATE_TO    End date, YYYY-MM-DD (default: 365 days ahead).
  MATCHES_OUTPUT         Output path (default: matches.json).
  ALLOW_EMPTY_MATCHES    Set to "true" to permit replacing existing data with
                         an empty schedule; otherwise empty results fail safely.

Requires: requests
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

API_URL = "https://spl.torneopal.fi/taso/rest/getMatches"
SITE_URL = "https://tulospalvelu.palloliitto.fi/"
LOGGER = logging.getLogger("fetch_matches")


@dataclass(frozen=True)
class Config:
    club_ids: tuple[str, ...]
    api_key: str
    date_from: date
    date_to: date
    output_file: Path
    allow_empty: bool

    @classmethod
    def from_env(cls) -> "Config":
        today = date.today()
        club_ids = tuple(
            value.strip()
            for value in os.getenv("PALLOLIITTO_CLUB_IDS", "10061").split(",")
            if value.strip()
        )
        if not club_ids:
            raise ValueError("PALLOLIITTO_CLUB_IDS ei sisällä yhtään seuratunnusta")
        date_from = date.fromisoformat(os.getenv("PALLOLIITTO_DATE_FROM", (today - timedelta(days=365)).isoformat()))
        date_to = date.fromisoformat(os.getenv("PALLOLIITTO_DATE_TO", (today + timedelta(days=365)).isoformat()))
        if date_from > date_to:
            raise ValueError("PALLOLIITTO_DATE_FROM on PALLOLIITTO_DATE_TO-arvoa myöhemmin")
        return cls(
            club_ids=club_ids,
            api_key=os.getenv("PALLOLIITTO_API_KEY", "").strip(),
            date_from=date_from,
            date_to=date_to,
            output_file=Path(os.getenv("MATCHES_OUTPUT", "matches.json")),
            allow_empty=os.getenv("ALLOW_EMPTY_MATCHES", "false").lower() in {"1", "true", "yes"},
        )


def create_session() -> requests.Session:
    """Create a session with conservative retries for transient API failures."""
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers.update({
        "User-Agent": "hjk-ottelut/1.0 (+https://github.com/exsmokey/hjk-ottelut)",
        "Referer": SITE_URL,
        "Origin": SITE_URL.rstrip("/"),
        "Accept": "application/json",
    })
    return session


def extract_match_list(payload: Any) -> list[dict[str, Any]]:
    """Accept common Torneopal response envelopes, validating their shape."""
    if isinstance(payload, list):
        matches = payload
    elif isinstance(payload, dict):
        matches = payload.get("matches")
        if matches is None:
            matches = payload.get("data")
            if isinstance(matches, dict):
                matches = matches.get("matches")
    else:
        matches = None
    if not isinstance(matches, list):
        raise ValueError("Torneopal-vastauksesta ei löytynyt ottelulistaa")
    return [match for match in matches if isinstance(match, dict)]


def fetch_matches(session: requests.Session, config: Config) -> list[dict[str, Any]]:
    """Fetch the configured date range for each club and deduplicate by ID."""
    found: dict[str, dict[str, Any]] = {}
    for club_id in config.club_ids:
        params: dict[str, str] = {
            "club_id": club_id,
            "date_from": config.date_from.isoformat(),
            "date_to": config.date_to.isoformat(),
        }
        if config.api_key:
            params["api_key"] = config.api_key
        response = session.get(API_URL, params=params, timeout=(10, 30))
        response.raise_for_status()
        matches = extract_match_list(response.json())
        LOGGER.info("club_id=%s: API palautti %d ottelua", club_id, len(matches))
        for index, match in enumerate(matches):
            match_id = get_value(match, "match_id", "id")
            # Keep entries without an API ID too; normalization gives them a
            # deterministic key based on their teams and kickoff time.
            key = str(match_id) if match_id not in (None, "") else fallback_match_id(match, index)
            found[key] = match
    return list(found.values())


def get_value(record: dict[str, Any], *keys: str, default: Any = "") -> Any:
    for key in keys:
        value = record.get(key)
        if value is not None and value != "":
            return value
    return default


def fallback_match_id(match: dict[str, Any], index: int) -> str:
    values = (
        get_value(match, "date", "match_date"),
        get_value(match, "time", "match_time"),
        get_value(match, "team_A_name", "home_team_name", "home"),
        get_value(match, "team_B_name", "away_team_name", "away"),
        index,
    )
    return "generated_" + "_".join(re.sub(r"[^a-zA-Z0-9_-]", "", str(v)) for v in values)


def normalize_kickoff(raw_date: Any, raw_time: Any) -> tuple[str, str]:
    """Return ISO date and HH:MM; handle date-only and ISO datetime values."""
    date_text = str(raw_date or "").strip()
    time_text = str(raw_time or "").strip()
    if not date_text:
        return "", time_text[:5]
    try:
        parsed = datetime.fromisoformat(date_text.replace("Z", "+00:00"))
    except ValueError:
        try:
            return date.fromisoformat(date_text[:10]).isoformat(), time_text[:5]
        except ValueError:
            return date_text[:10], time_text[:5]
    if "T" in date_text or " " in date_text:
        if not time_text:
            time_text = parsed.strftime("%H:%M")
        return parsed.date().isoformat(), time_text[:5]
    return parsed.date().isoformat(), time_text[:5]


def normalize_score(match: dict[str, Any]) -> tuple[str, Any, Any]:
    """Normalize common Torneopal score fields while preserving raw result text."""
    home_score = get_value(match, "team_A_goals", "team_A_score", "home_score", "goals_home", default=None)
    away_score = get_value(match, "team_B_goals", "team_B_score", "away_score", "goals_away", default=None)
    raw_result = get_value(match, "result", "score", "match_result", default="")
    if home_score is not None and away_score is not None:
        score = f"{home_score}–{away_score}"
    else:
        score = str(raw_result).strip()
        parsed = re.search(r"(\d+)\s*[-–:]\s*(\d+)", score)
        if parsed:
            home_score, away_score = parsed.group(1), parsed.group(2)
    return score, home_score, away_score


def normalize_match(match: dict[str, Any]) -> dict[str, Any]:
    """Map Torneopal fields to the stable JSON schema used by index.html."""
    home = str(get_value(match, "team_A_name", "home_team_name", "home", "team_A")).strip()
    away = str(get_value(match, "team_B_name", "away_team_name", "away", "team_B")).strip()
    raw_date = get_value(match, "date", "match_date", "date_time")
    raw_time = get_value(match, "time", "match_time", "kickoff")
    match_date, match_time = normalize_kickoff(raw_date, raw_time)
    score, home_score, away_score = normalize_score(match)
    match_id = get_value(match, "match_id", "id")
    if match_id in (None, ""):
        match_id = fallback_match_id(match, 0)

    return {
        "match_id": str(match_id),
        "date": match_date,
        "time": match_time,
        "category": str(get_value(match, "category_name", "category", default="Muu")).strip(),
        "competition": str(get_value(match, "competition_name", "competition", "series_name")).strip(),
        "home": home,
        "away": away,
        "venue": str(get_value(match, "venue_name", "venue", default="Kenttä avoin")).strip(),
        "city": str(get_value(match, "venue_city_name", "city")).strip(),
        "score": score,
        "home_score": home_score,
        "away_score": away_score,
        "status": str(get_value(match, "status", "match_status", "state")).strip(),
        "is_hjk_home": "hjk" in home.casefold(),
    }


def load_previous_matches(path: Path) -> dict[str, dict[str, Any]]:
    try:
        with path.open(encoding="utf-8") as file:
            payload = json.load(file)
        return {
            str(match["match_id"]): match
            for match in payload.get("matches", [])
            if isinstance(match, dict) and match.get("match_id")
        }
    except (OSError, json.JSONDecodeError, TypeError, KeyError):
        return {}


def track_changes(match: dict[str, Any], previous: dict[str, Any], now: datetime) -> dict[str, Any]:
    old = previous.get(match["match_id"], {})
    changed_at = old.get("changed_at")
    change_note = old.get("change_note")
    differences = []
    if old:
        if old.get("date") != match["date"] or old.get("time") != match["time"]:
            differences.append(f"Aiempi aika: {old.get('date', '')} {old.get('time', '')}".strip())
        if old.get("venue") != match["venue"]:
            differences.append(f"Aiempi kenttä: {old.get('venue', '')}")
        if old.get("score") != match["score"]:
            differences.append(f"Aiempi tulos: {old.get('score', '')}")
    if differences:
        changed_at = now.isoformat()
        change_note = " | ".join(differences)

    changed = False
    if changed_at:
        try:
            changed_time = datetime.fromisoformat(changed_at)
            if changed_time.tzinfo is None:
                changed_time = changed_time.replace(tzinfo=timezone.utc)
            changed = now - changed_time < timedelta(hours=72)
        except ValueError:
            changed_at, change_note = None, None
    match.update(changed=changed, changed_at=changed_at, change_note=change_note)
    return match


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Write in the destination directory and replace atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, delete=False
        ) as temp_file:
            temp_name = temp_file.name
            json.dump(payload, temp_file, ensure_ascii=False, indent=2)
            temp_file.write("\n")
        os.replace(temp_name, path)
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)


def build_schedule(config: Config) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    with create_session() as session:
        raw_matches = fetch_matches(session, config)

    matches_by_id: dict[str, dict[str, Any]] = {}
    previous = load_previous_matches(config.output_file)
    for raw_match in raw_matches:
        match = normalize_match(raw_match)
        if not match["home"] or not match["away"]:
            LOGGER.warning("Ohitetaan nimetön ottelu %s", match["match_id"])
            continue
        if match["date"] and not (config.date_from.isoformat() <= match["date"] <= config.date_to.isoformat()):
            continue
        matches_by_id[match["match_id"]] = track_changes(match, previous, now)

    matches = sorted(
        matches_by_id.values(),
        key=lambda item: (item["date"] or "9999-99-99", item["time"] or "99:99", item["category"]),
    )
    if not matches and not config.allow_empty:
        raise RuntimeError(
            "API-kysely ei tuottanut otteluita; matches.json jätettiin ennalleen. "
            "Tarkista PALLOLIITTO_CLUB_IDS/API-vastaus tai aseta ALLOW_EMPTY_MATCHES=true "
            "jos tyhjä otteluohjelma on tarkoituksellinen."
        )

    payload = {
        "updated_at": now.isoformat(),
        "date_from": config.date_from.isoformat(),
        "date_to": config.date_to.isoformat(),
        "count": len(matches),
        "matches": matches,
    }
    write_json_atomic(config.output_file, payload)
    LOGGER.info("Tallennettiin %d ottelua tiedostoon %s", len(matches), config.output_file)
    return payload


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    config = Config.from_env()
    LOGGER.info("Haetaan ottelut %s–%s; club_id(t): %s", config.date_from, config.date_to, ", ".join(config.club_ids))
    build_schedule(config)


if __name__ == "__main__":
    main()
