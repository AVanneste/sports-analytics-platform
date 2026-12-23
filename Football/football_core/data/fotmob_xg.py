"""Match-level expected goals (Opta xG) from FotMob.

A league season's fixture page embeds every match (id, date, teams, score) in its __NEXT_DATA__
JSON. Each played match's team xG comes from FotMob's public match-details JSON. Matches are cached
per league under data/raw/xg/ with FotMob's match id, so a match is fetched once, and
``xg_scraper.attach_xg`` joins them to the football-data matches. The top five leagues' rows without a
match id are Understat's (2014 to 31 Oct 2026, when that site went offline); FotMob continues from there.
"""
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests

from football_core.config import RAW_DATA_DIR

logger = logging.getLogger(__name__)

FOTMOB_LEAGUES = {"Belgium": (40, "first-division-a"), "Eredivisie": (57, "eredivisie"),
                  "PrimeiraLiga": (61, "liga-portugal"), "ScottishPrem": (64, "premiership"),
                  "EPL": (47, "premier-league"), "LaLiga": (87, "laliga"), "SerieA": (55, "serie"),
                  "Bundesliga": (54, "bundesliga"), "Ligue1": (53, "ligue-1")}
FIRST_SEASON = 2020  # enough history for the ratings' time decay before the backtest windows
RECHECK_DAYS = 7  # a recent match without xG is fetched again for this long (stats can arrive late)
XG_DIR = RAW_DATA_DIR / "xg"
COLUMNS = ["date", "home_team", "away_team", "home_xg", "away_xg", "home_goals", "away_goals", "match_id"]
BASE_URL = "https://www.fotmob.com"
_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:131.0) Gecko/20100101 Firefox/131.0",
                         "Accept-Language": "en-GB,en;q=0.9"})
_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def current_season(today: Optional[datetime] = None) -> int:
    today = today or datetime.now()
    return today.year if today.month >= 7 else today.year - 1


def _get(url: str, params: Optional[Dict] = None, retries: int = 2) -> requests.Response:
    for attempt in range(retries + 1):
        try:
            response = _SESSION.get(url, params=params, timeout=30)
        except requests.ConnectionError:  # dropped connections happen; retry like a 5xx
            if attempt == retries:
                raise
            time.sleep(10 * (attempt + 1))
            continue
        if response.status_code not in (429, 500, 502, 503, 504) or attempt == retries:
            response.raise_for_status()
            return response
        time.sleep(10 * (attempt + 1))


def page_data(path: str) -> Dict:
    """The JSON a FotMob page embeds, e.g. ``page_data("teams/8456")``: the same payload as its
    /api/data endpoint, which needs a signed browser header since Dec 2026."""
    found = _NEXT_DATA.search(_get(f"{BASE_URL}/{path}").text)
    if not found:
        raise ValueError(f"no __NEXT_DATA__ on {path}")
    props = json.loads(found.group(1))["props"]["pageProps"]
    fallback = props.get("fallback") or {}  # team and player pages nest it under one key
    return next(iter(fallback.values())) if fallback else props


def parse_fixtures(next_data: Dict) -> List[Dict]:
    """Finished matches (id, date, teams, score) from a league fixture page's __NEXT_DATA__."""
    rows = []
    for m in next_data["props"]["pageProps"].get("fixtures", {}).get("allMatches", []):
        status = m.get("status") or {}
        score = re.fullmatch(r"\s*(\d+)\s*-\s*(\d+)\s*", status.get("scoreStr") or "")
        if not status.get("finished") or status.get("cancelled") or status.get("awarded") or not score:
            continue
        rows.append({"match_id": int(m["id"]), "date": status["utcTime"][:10],
                     "home_team": m["home"]["name"], "away_team": m["away"]["name"],
                     "home_goals": int(score.group(1)), "away_goals": int(score.group(2))})
    return rows


def season_matches(league_key: str, season: int) -> List[Dict]:
    league_id, slug = FOTMOB_LEAGUES[league_key]
    html = _get(f"{BASE_URL}/leagues/{league_id}/fixtures/{slug}", {"season": f"{season}/{season + 1}"}).text
    found = _NEXT_DATA.search(html)
    if not found:
        raise ValueError(f"no __NEXT_DATA__ on the {league_key} {season} fixture page")
    return parse_fixtures(json.loads(found.group(1)))


def parse_match_xg(details: Dict, league_id: int) -> Optional[Tuple[float, float]]:
    """(home xG, away xG) from a match-details payload; None without xG or for another competition."""
    if int((details.get("general") or {}).get("parentLeagueId") or -1) != league_id:
        return None
    try:
        groups = details["content"]["stats"]["Periods"]["All"]["stats"]
    except (KeyError, TypeError):
        return None
    for group in groups:
        for stat in group.get("stats") or []:
            values = stat.get("stats") or []
            if stat.get("key") == "expected_goals" and len(values) == 2 and None not in values:
                try:
                    return float(values[0]), float(values[1])
                except (TypeError, ValueError):
                    return None
    return None


def match_xg(match_id: int, league_id: int) -> Optional[Tuple[float, float]]:
    details = page_data(f"match/{match_id}")
    return parse_match_xg(details, league_id)


def load_fotmob_xg(league_key: str) -> pd.DataFrame:
    path = XG_DIR / f"{league_key}.csv"
    if not path.exists():
        return pd.DataFrame(columns=COLUMNS)
    return pd.read_csv(path).reindex(columns=COLUMNS).astype({"match_id": "Int64"})


def update_fotmob_xg(seasons: Optional[Iterable[int]] = None, leagues: Optional[Iterable[str]] = None,
                     pause: float = 1.0, today: Optional[datetime] = None) -> Dict[str, int]:
    """Fetch xG for played matches not cached yet: the current season by default, every season from
    FIRST_SEASON when a league has no cache. Progress is saved after each season."""
    today = today or datetime.now(timezone.utc).replace(tzinfo=None)
    counts = {}
    for league_key in leagues or FOTMOB_LEAGUES:
        league_id = FOTMOB_LEAGUES[league_key][0]
        cached = load_fotmob_xg(league_key)
        todo = list(seasons) if seasons is not None else (
            [current_season(today)] if not cached.empty else list(range(FIRST_SEASON, current_season(today) + 1)))
        recheck_from = (today - pd.Timedelta(days=RECHECK_DAYS)).strftime("%Y-%m-%d")
        done = set(cached.loc[cached["home_xg"].notna() | (cached["date"] < recheck_from), "match_id"].dropna().astype(int))
        understat_to = cached.loc[cached["match_id"].isna(), "date"].max() if cached["match_id"].isna().any() else ""
        for season in todo:
            try:
                matches = [m for m in season_matches(league_key, season) if m["match_id"] not in done and m["date"] > understat_to]
            except (requests.RequestException, ValueError, KeyError) as e:
                logger.warning(f"[FotMob xG] {league_key} {season}: {e}")
                continue
            rows = []
            for m in matches:
                time.sleep(pause)
                try:
                    xg = match_xg(m["match_id"], league_id)
                except (requests.RequestException, ValueError) as e:
                    logger.warning(f"[FotMob xG] match {m['match_id']}: {e}")
                    continue
                rows.append({**m, "home_xg": xg[0] if xg else np.nan, "away_xg": xg[1] if xg else np.nan})
            if rows:
                new = pd.DataFrame(rows, columns=COLUMNS).astype({"match_id": "Int64"})
                kept = cached[~cached["match_id"].isin(new["match_id"])]  # never by duplicate ids: Understat rows have none
                cached = pd.concat([kept, new], ignore_index=True).sort_values(["date", "home_team"])
                XG_DIR.mkdir(parents=True, exist_ok=True)
                cached[COLUMNS].to_csv(XG_DIR / f"{league_key}.csv", index=False)
            with_xg = sum(r["home_xg"] == r["home_xg"] for r in rows)
            logger.info(f"[FotMob xG] {league_key} {season}: {len(rows)} new matches, {with_xg} with xG")
        counts[league_key] = int(cached["home_xg"].notna().sum())
    return counts


def stale_xg(results: Dict[str, pd.DataFrame], max_days: int = 10) -> List[str]:
    """Leagues whose newest xG is over ``max_days`` older than their newest result, as readable lines
    (Understat's end went unnoticed for seven weeks: a source that stops only logs a warning)."""
    out = []
    for league_key in FOTMOB_LEAGUES:
        if league_key not in results or results[league_key].empty:
            continue
        cached = load_fotmob_xg(league_key)
        newest = pd.to_datetime(cached.loc[cached["home_xg"].notna(), "date"]).max()
        played = results[league_key]["Date"].max()
        if pd.isna(newest) or (played.normalize() - newest).days > max_days:
            out.append(f"{league_key}: xG until {'never' if pd.isna(newest) else newest.date()}, results until {played.date()}")
    return out


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    update_fotmob_xg()
