#!/usr/bin/env python3
"""Scrape Palloliitto's rendered match list using Playwright (no API key/API calls)."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

LOGGER = logging.getLogger("scrape_matches")
DEFAULT_TEAM_URL = "[LIITÄ TÄHÄN JOUKKUEEN TULOSPALVELU-URL]"
OUTPUT_FILE = Path("data/matches.json")

# Palloliiton sivupohja voi muuttua. Useita tavallisia rivirakenteita kokeillaan;
# tulostettu ensimmäisen rivin DOM-rakenne auttaa tarvittaessa selectorien päivityksessä.
ROW_SELECTORS = (
    "table tbody tr",
    '[role="row"]',
    "li.match-row",
    '[class*="match-row"]',
    '[class*="fixture-row"]',
    '[class*="match-item"]',
)
COOKIE_BUTTON_NAMES = re.compile(
    r"hyväksy|salli kaikki|accept|allow all|agree|jatka|ok", re.IGNORECASE
)
DATE_RE = re.compile(r"\b(?:\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{4}-\d{2}-\d{2})\b")
TIME_RE = re.compile(r"\b(?:[01]?\d|2[0-3]):[0-5]\d\b")
SCORE_RE = re.compile(r"(?<!\d)(\d{1,2})\s*[-–:]\s*(\d{1,2})(?!\d)")


def clean(value: Any) -> str:
    """Normalize whitespace and line breaks in rendered text."""
    return re.sub(r"\s+", " ", str(value or "")).strip()


def accept_cookie_banner(page: Any) -> None:
    """Click a likely consent button if a cookie banner is present."""
    for button in page.get_by_role("button").all():
        try:
            name = clean(button.inner_text(timeout=500))
            if name and COOKIE_BUTTON_NAMES.search(name):
                button.click(timeout=1500)
                LOGGER.info("Suljettiin evästeilmoitus painikkeella: %s", name)
                return
        except PlaywrightTimeoutError:
            continue
        except Exception:
            # Bannerin voi sulkea myös sivun muu elementti; jatketaan poimintaa.
            continue


def find_match_rows(page: Any) -> tuple[list[dict[str, Any]], str]:
    """Find rendered match rows and return their visible text/DOM diagnostics."""
    for selector in ROW_SELECTORS:
        rows = page.locator(selector)
        try:
            count = rows.count()
        except Exception:
            continue
        if count:
            result = page.locator(selector).evaluate_all(
                """elements => elements.map(el => {
                  const text = node => (node?.innerText || node?.textContent || '')
                    .replace(/\\s+/g, ' ').trim();
                  const pick = selectors => {
                    for (const selector of selectors) {
                      const node = el.querySelector(selector);
                      if (node && text(node)) return text(node);
                    }
                    return '';
                  };
                  const teamNodes = [...el.querySelectorAll('[class*="team"]')]
                    .filter(node => ![...node.querySelectorAll('[class*="team"]')]
                      .some(child => text(child) === text(node)))
                    .map(text).filter(Boolean);
                  const cells = [...el.querySelectorAll('td, [role="cell"]')]
                    .map(text).filter(Boolean);
                  const direct = [...el.children].map(text).filter(Boolean);
                  return {
                    text: text(el),
                    parts: cells.length ? cells : direct,
                    teams: [...new Set(teamNodes)],
                    date: pick(['time[datetime]', '[class*="date"]', '[data-date]']),
                    time: pick(['[class*="time"]', 'time']),
                    competition: pick(['[class*="competition"]', '[class*="league"]', '[class*="series"]']),
                    venue: pick(['[class*="venue"]', '[class*="field"]', '[class*="location"]']),
                    className: String(el.className || ''),
                    tag: el.tagName.toLowerCase(),
                    html: el.outerHTML.slice(0, 1200)
                  };
                })"""
            )
            # Ignore empty headings and duplicate nested row elements.
            result = [row for row in result if clean(row.get("text"))]
            if result:
                return result, selector

    # Fallback for non-table layouts with unfamiliar row class names. Keep this
    # restricted to visible list-like nodes containing a recognizable date/time.
    result = page.evaluate(
        """() => {
          const clean = node => (node.innerText || '').replace(/\\s+/g, ' ').trim();
          const date = /(?:\\d{1,2}[./-]\\d{1,2}[./-]\\d{2,4}|\\d{4}-\\d{2}-\\d{2})/;
          const time = /\\b(?:[01]?\\d|2[0-3]):[0-5]\\d\\b/;
          const nodes = [...document.querySelectorAll('tr, li, article, [class*="match"]')];
          return nodes.filter(el => {
            const value = clean(el);
            return value && (date.test(value) || time.test(value)) &&
              ![...el.children].some(child => clean(child) === value);
          }).map(el => ({
            text: clean(el),
            parts: [...el.children].map(clean).filter(Boolean),
            teams: [...el.querySelectorAll('[class*="team"]')].map(clean).filter(Boolean),
            date: '', time: '', competition: '', venue: '',
            className: String(el.className || ''), tag: el.tagName.toLowerCase(),
            html: el.outerHTML.slice(0, 1200)
          }));
        }"""
    )
    # Deduplicate fallback elements by their rendered text.
    unique: dict[str, dict[str, Any]] = {}
    for row in result:
        text = clean(row.get("text"))
        if text:
            unique.setdefault(text, row)
    return list(unique.values()), "fallback: tr/li/article/[class*=match]"


def extract_match(row: dict[str, Any]) -> dict[str, Any] | None:
    text = clean(row.get("text"))
    if not text:
        return None

    date_text = clean(row.get("date"))
    time_text = clean(row.get("time"))
    date_match = DATE_RE.search(date_text) or DATE_RE.search(text)
    time_match = TIME_RE.search(time_text) or TIME_RE.search(text)
    match_date = date_match.group(0) if date_match else ""
    match_time = time_match.group(0) if time_match else ""

    parts = [clean(part) for part in row.get("parts", []) if clean(part)]
    score_match = SCORE_RE.search(text)
    score = score_match.group(0).replace(" ", "") if score_match else None

    teams = []
    for team in row.get("teams", []):
        team = clean(team)
        if team and team not in teams and not DATE_RE.search(team) and not SCORE_RE.fullmatch(team):
            teams.append(team)
    # Prefer the visible team-name elements; otherwise infer teams from the row's
    # cells/direct children around the result column.
    if len(teams) < 2:
        candidates = []
        for part in parts:
            if (DATE_RE.search(part) or TIME_RE.search(part) or SCORE_RE.fullmatch(part)
                    or part.casefold() in {"vs", "v", "-", "–", "tulossa", "peruttu"}):
                continue
            if part not in candidates:
                candidates.append(part)
        if len(candidates) >= 2:
            teams = candidates[:2]

    if len(teams) < 2 and score_match:
        left = clean(text[:score_match.start()])
        right = clean(text[score_match.end():])
        left = DATE_RE.sub("", left)
        left = TIME_RE.sub("", left)
        # Remove common separators left behind after stripping date/time.
        left = clean(left.strip(" |,;:-–"))
        right = clean(right.strip(" |,;:-–"))
        if left and right:
            teams = [left, right]

    if len(teams) < 2:
        return None

    home, away = teams[0], teams[1]
    competition = clean(row.get("competition"))
    venue = clean(row.get("venue"))
    # Table cells commonly have date, time, home, score, away, competition, venue.
    if not competition and len(parts) >= 6:
        competition = parts[-2]
    if not venue and len(parts) >= 7:
        venue = parts[-1]

    return {
        "date": match_date,
        "time": match_time,
        "home": home,
        "away": away,
        "score": score,
        "competition": competition,
        "venue": venue,
    }


def scrape_matches(team_url: str) -> list[dict[str, Any]]:
    """Load the public team page in Chromium and scrape its rendered DOM."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(locale="fi-FI")
        try:
            page.goto(team_url, wait_until="domcontentloaded", timeout=60_000)
            try:
                page.wait_for_load_state("networkidle", timeout=15_000)
            except PlaywrightTimeoutError:
                LOGGER.info("Sivu ei siirtynyt networkidle-tilaan; jatketaan DOM:n perusteella")
            accept_cookie_banner(page)
            # Give client-rendered match lists a short opportunity to appear.
            page.wait_for_timeout(1200)
            rows, selector = find_match_rows(page)
            matches = [match for row in rows if (match := extract_match(row))]
            LOGGER.info("Ottelurivejä löytyi %d (selector: %s)", len(matches), selector)
            if rows:
                LOGGER.info("Ensimmäisen löydetyn rivin DOM-rakenne: %s", json.dumps(rows[0], ensure_ascii=False))
            else:
                LOGGER.info("Ottelurivejä ei löytynyt. Sivun otsikko: %s", page.title())
            return matches
        finally:
            browser.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    team_url = os.getenv("TEAM_URL", DEFAULT_TEAM_URL).strip()
    if not team_url or team_url == DEFAULT_TEAM_URL:
        raise ValueError("Aseta TEAM_URL joukkueen Palloliiton tulospalvelusivun URL-osoitteeksi")

    matches = scrape_matches(team_url)
    if not matches:
        # Älä koske olemassa olevaan tiedostoon, jos poiminta epäonnistuu.
        raise RuntimeError(f"Sivulta ei löytynyt otteluita; {OUTPUT_FILE} jätettiin ennalleen")

    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_FILE.write_text(
        json.dumps(matches, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    LOGGER.info("Tallennettiin %d ottelua tiedostoon %s", len(matches), OUTPUT_FILE)


if __name__ == "__main__":
    main()
