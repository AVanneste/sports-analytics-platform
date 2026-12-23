"""Joins the cached match-level expected goals (fotmob_xg.py) to the football-data matches.

``attach_xg`` learns the team-name mapping from matches played on the same day with the same score
instead of relying on a hand-written alias table.
"""
from typing import Dict, Optional

import numpy as np
import pandas as pd

from football_core.data.fotmob_xg import FOTMOB_LEAGUES, load_fotmob_xg


RENAMED = {"Waasland-Beveren": "Beveren"}  # one club under two football-data names, one at FotMob


def _team_name_map(matches: pd.DataFrame, xg: pd.DataFrame, min_matches: int = 2) -> Dict[str, str]:
    """xG source team name -> football-data team name, from matches on the same day with the same score.

    Pairings are accepted most frequent first and each football-data name is used once, so the odd
    coincidental pairing cannot displace a team's true name.
    """
    fd = matches[["Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG"]].assign(day=matches["Date"].dt.normalize())
    us = xg.assign(day=pd.to_datetime(xg["date"]))
    pairs = []
    for shift in (0, 1, -1):  # kick-off dates can differ by a day across time zones
        j = us.assign(day=us["day"] + pd.Timedelta(days=shift)).merge(
            fd, left_on=["day", "home_goals", "away_goals"], right_on=["day", "FTHG", "FTAG"])
        pairs += [j[["home_team", "HomeTeam"]].set_axis(["us", "fd"], axis=1),
                  j[["away_team", "AwayTeam"]].set_axis(["us", "fd"], axis=1)]
    if not pairs:
        return {}
    counts = pd.concat(pairs).value_counts()
    name_map: Dict[str, str] = {}
    for (us_name, fd_name), n in counts.items():  # most frequent pairing first
        if n >= min_matches and us_name not in name_map and fd_name not in name_map.values():
            name_map[us_name] = fd_name
    return name_map


def attach_xg(matches: pd.DataFrame, league_key: str, xg: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    """Football-data matches with HxG / AxG columns (NaN where the xG source has no matching game)."""
    out = matches.copy()
    out["HxG"], out["AxG"] = np.nan, np.nan
    if league_key not in FOTMOB_LEAGUES:
        return out
    xg = load_fotmob_xg(league_key) if xg is None else xg
    if xg.empty or out.empty:
        return out
    played = out[["Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG"]].replace({"HomeTeam": RENAMED, "AwayTeam": RENAMED})
    named = []
    for _, source in xg.groupby(xg["match_id"].isna()):  # Understat and FotMob spell teams differently: one map each
        names = _team_name_map(played, source)
        named.append(source.assign(HomeTeam=source["home_team"].map(names), AwayTeam=source["away_team"].map(names)))
    us = pd.concat(named).assign(us_date=lambda x: pd.to_datetime(x["date"])).dropna(
        subset=["HomeTeam", "AwayTeam", "home_xg", "away_xg"])
    joined = (played[["Date", "HomeTeam", "AwayTeam"]].assign(pos=np.arange(len(out)))
              .merge(us[["HomeTeam", "AwayTeam", "us_date", "home_xg", "away_xg"]], on=["HomeTeam", "AwayTeam"]))
    joined = joined[(joined["Date"].dt.normalize() - joined["us_date"]).abs() <= pd.Timedelta(days=2)]
    joined = joined.drop_duplicates(subset="pos")
    out.iloc[joined["pos"].to_numpy(), out.columns.get_indexer(["HxG", "AxG"])] = joined[["home_xg", "away_xg"]].to_numpy()
    return out
