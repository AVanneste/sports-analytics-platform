"""Scraped data sources: FotMob xG, Wikidata birth dates and Opta Power Rankings."""
from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest


# ------------------------------------------------------------------ FotMob xG
def _fixture_page(*matches):
    return {"props": {"pageProps": {"fixtures": {"allMatches": list(matches)}}}}


def _fixture(mid, home, away, score="2 - 1", finished=True, **status):
    return {"id": str(mid), "home": {"name": home}, "away": {"name": away},
            "status": {"utcTime": "2025-08-02T18:45:00Z", "finished": finished, "scoreStr": score, **status}}


def _details(league_id, xg=("1.18", "0.26")):
    return {"general": {"parentLeagueId": league_id},
            "content": {"stats": {"Periods": {"All": {"stats": [
                {"stats": [{"key": "ShotsOnTarget", "stats": [4, 2]}, {"key": "expected_goals", "stats": list(xg)}]}]}}}}}


def test_fotmob_fixtures_keep_played_matches_only():
    from football_core.data.fotmob_xg import parse_fixtures
    rows = parse_fixtures(_fixture_page(
        _fixture(1, "Club Brugge", "Genk"),
        _fixture(2, "Gent", "Antwerp", score="", finished=False),
        _fixture(3, "Westerlo", "Dender", score="0 - 3", awarded=True),
    ))
    assert rows == [{"match_id": 1, "date": "2025-08-02", "home_team": "Club Brugge", "away_team": "Genk",
                     "home_goals": 2, "away_goals": 1}]


def test_fotmob_page_data_reads_the_embedded_payload(monkeypatch):
    import json
    from types import SimpleNamespace
    from football_core.data import fotmob_xg
    pages = {"leagues/47": {"stats": {"players": []}},             # league and match pages: the payload itself
             "teams/8456": {"fallback": {"team-8456": {"squad": 1}}}}  # team and player pages: under one key
    html = lambda props: f'<script id="__NEXT_DATA__" type="application/json">{json.dumps({"props": {"pageProps": props}})}</script>'
    monkeypatch.setattr(fotmob_xg, "_get", lambda url: SimpleNamespace(text=html(pages[url.split(".com/")[1]])))
    assert fotmob_xg.page_data("leagues/47") == {"stats": {"players": []}}
    assert fotmob_xg.page_data("teams/8456") == {"squad": 1}
    monkeypatch.setattr(fotmob_xg, "_get", lambda url: SimpleNamespace(text="<html>blocked</html>"))
    with pytest.raises(ValueError):
        fotmob_xg.page_data("teams/1")


def test_fotmob_match_xg_needs_the_right_competition_and_both_values():
    from football_core.data.fotmob_xg import parse_match_xg
    assert parse_match_xg(_details(40), 40) == (1.18, 0.26)
    assert parse_match_xg(_details(42), 40) is None  # a cup or European match
    assert parse_match_xg(_details(40, xg=(None, None)), 40) is None
    assert parse_match_xg({"general": {"parentLeagueId": 40}, "content": {"stats": None}}, 40) is None


def test_fotmob_update_fetches_each_match_once_but_rechecks_recent_gaps(tmp_path, monkeypatch):
    from football_core.data import fotmob_xg as fx
    monkeypatch.setattr(fx, "XG_DIR", tmp_path)
    played = [dict(match_id=i, date=d, home_team="A", away_team="B", home_goals=1, away_goals=0)
              for i, d in ((1, "2025-08-01"), (2, "2025-08-20"), (3, "2025-09-25"))]
    monkeypatch.setattr(fx, "season_matches", lambda league, season: played)
    calls = []

    def fake_xg(mid, league_id):
        calls.append(mid)
        return None if mid == 3 else (1.5, 0.5)  # match 3's stats are not out yet

    monkeypatch.setattr(fx, "match_xg", fake_xg)
    today = datetime(2025, 9, 28)
    fx.update_fotmob_xg(seasons=[2025], leagues=["Belgium"], pause=0, today=today)
    assert calls == [1, 2, 3]
    cached = fx.load_fotmob_xg("Belgium")
    assert len(cached) == 3 and cached["home_xg"].isna().sum() == 1
    calls.clear()
    fx.update_fotmob_xg(seasons=[2025], leagues=["Belgium"], pause=0, today=today)
    assert calls == [3]  # only the recent match still missing xG
    calls.clear()
    fx.update_fotmob_xg(seasons=[2025], leagues=["Belgium"], pause=0, today=datetime(2025, 10, 20))
    assert calls == []  # given up after a week


def test_fotmob_xg_joins_like_understat():
    from football_core.data.xg_scraper import attach_xg
    fd = pd.DataFrame({"Date": pd.to_datetime(["2025-08-02", "2025-08-09", "2025-08-16"]),
                       "HomeTeam": ["Club Brugge", "Genk", "Club Brugge"], "AwayTeam": ["Genk", "Club Brugge", "Genk"],
                       "FTHG": [2, 0, 1], "FTAG": [1, 0, 1]})
    fm = pd.DataFrame({"date": ["2025-08-02", "2025-08-09", "2025-08-16"], "home_team": ["Club Brugge KV", "KRC Genk", "Club Brugge KV"],
                       "away_team": ["KRC Genk", "Club Brugge KV", "KRC Genk"], "home_xg": [1.8, 0.7, np.nan],
                       "away_xg": [0.9, 1.1, np.nan], "home_goals": [2, 0, 1], "away_goals": [1, 0, 1], "match_id": [1, 2, 3]})
    out = attach_xg(fd, "Belgium", xg=fm)
    assert out["HxG"].tolist()[:2] == [1.8, 0.7] and np.isnan(out["HxG"].iloc[2])


def test_fotmob_continues_an_understat_cache_despite_other_team_names(tmp_path, monkeypatch):
    from football_core.data import fotmob_xg as fx
    from football_core.data.xg_scraper import attach_xg
    monkeypatch.setattr(fx, "XG_DIR", tmp_path)
    days = ["2026-10-17", "2026-10-24", "2026-11-07", "2026-11-14"]
    fd = pd.DataFrame({"Date": pd.to_datetime(days), "HomeTeam": ["Spurs", "Leeds"] * 2, "AwayTeam": ["Leeds", "Spurs"] * 2,
                       "FTHG": [2, 0, 1, 3], "FTAG": [1, 0, 1, 0]})
    pd.DataFrame({"date": days[:2], "home_team": ["Tottenham", "Leeds"], "away_team": ["Leeds", "Tottenham"], "home_xg": [1.1, 0.2],
                  "away_xg": [0.9, 0.3], "home_goals": [2, 0], "away_goals": [1, 0]}).to_csv(tmp_path / "EPL.csv", index=False)
    assert fx.stale_xg({"EPL": fd}) == ["EPL: xG until 2026-10-24, results until 2026-11-14"]
    names = {"Spurs": "Tottenham Hotspur", "Leeds": "Leeds United"}
    monkeypatch.setattr(fx, "season_matches", lambda league, season: [
        {"match_id": i, "date": d, "home_team": names[h], "away_team": names[a], "home_goals": hg, "away_goals": ag}
        for i, (d, h, a, hg, ag) in enumerate(zip(days, fd.HomeTeam, fd.AwayTeam, fd.FTHG, fd.FTAG))])
    calls = []
    monkeypatch.setattr(fx, "match_xg", lambda mid, league: calls.append(mid) or (2.0, 0.5))
    fx.update_fotmob_xg(seasons=[2026], leagues=["EPL"], pause=0, today=datetime(2026, 11, 16))
    assert calls == [2, 3]  # Understat's matches are not fetched again
    assert len(fx.load_fotmob_xg("EPL")) == 4  # and its rows, which have no match id, are all kept
    assert attach_xg(fd, "EPL")["HxG"].tolist() == [1.1, 0.2, 2.0, 2.0]
    assert fx.stale_xg({"EPL": fd}) == []


# ------------------------------------------------------------------ Wikidata birth dates
def _person(label, dob, tour="atp", links=10, qid=None):
    return {"qid": qid or label, "tour": tour, "labels": {label}, "dob": dob, "links": links}


def _spans(*names, tour="atp", first="2020-01-01", last="2025-01-01"):
    return pd.DataFrame({"name": list(names), "tour": tour, "first": pd.Timestamp(first), "last": pd.Timestamp(last)})


def test_parse_tennis_data_names():
    from tennis_core.data.birthdates import parse_name
    assert parse_name("Auger-Aliassime F.") == (["auger", "aliassime"], "f", False)
    assert parse_name("Fernandez L.A.") == (["fernandez"], "la", True)
    assert parse_name("Wang Xin.") == (["wang"], "xin", False)


def test_wikidata_names_match_tennis_data_spellings():
    from tennis_core.data.birthdates import match_players
    people = [
        _person("Félix Auger-Aliassime", "2000-08-08"),
        _person("Christopher O'Connell", "1994-06-03"),
        _person("Laslo Đere", "1995-06-02"),
        _person("Julia Görges", "1988-11-02", tour="wta"),
        _person("Wang Xinyu", "2001-09-26", tour="wta"),
        _person("Wang Xiyu", "2001-03-28", tour="wta"),
        _person("Leylah Fernandez", "2002-09-06", tour="wta"),
        _person("Roberto Bautista Agut", "1988-04-14"),
    ]
    spans = pd.concat([_spans("Auger-Aliassime F.", "O Connell C.", "Djere L.", "Bautista R."),
                       _spans("Goerges J.", "Wang Xin.", "Wang Xiy.", "Fernandez L.A.", tour="wta", first="2019-01-01")])
    got = dict(zip(match_players(spans, people)["name"], match_players(spans, people)["birthdate"]))
    assert got == {"Auger-Aliassime F.": "2000-08-08", "O Connell C.": "1994-06-03", "Djere L.": "1995-06-02",
                   "Bautista R.": "1988-04-14", "Goerges J.": "1988-11-02", "Wang Xin.": "2001-09-26",
                   "Wang Xiy.": "2001-03-28", "Fernandez L.A.": "2002-09-06"}


def test_ambiguous_or_implausible_people_are_left_unmatched():
    from tennis_core.data.birthdates import match_players
    people = [_person("Marta Kostyuk", "2002-06-28", tour="wta", links=40),
              _person("Mariya Kostyuk", "1990-01-01", tour="wta", links=3),
              _person("Caroline Dolehide", "1998-09-05", tour="wta", links=10),
              _person("Courtney Dolehide", "1996-01-01", tour="wta", links=8),
              _person("Andrea Rossi", "1950-01-01")]
    table = match_players(pd.concat([_spans("Kostyuk M.", "Dolehide C.", tour="wta"), _spans("Rossi A.")]), people)
    assert dict(zip(table["name"], table["birthdate"])) == {"Kostyuk M.": "2002-06-28"}  # clear favourite only


def test_player_age_lookup(tmp_path, monkeypatch):
    from tennis_core.data import birthdates
    from tennis_core.data.player_profiles import get_player_age
    path = tmp_path / "births.csv"
    pd.DataFrame({"name": ["Sakkari M.", "Wang Xiy."], "tour": "wta", "birthdate": ["1995-07-25", "2001-03-28"],
                  "wikidata": ["Q1", "Q2"]}).to_csv(path, index=False)
    monkeypatch.setattr(birthdates, "BIRTHDATES_PATH", path)
    birthdates.load_birthdates.cache_clear()
    birthdates.birthdate_for.cache_clear()
    try:
        assert get_player_age("Sakkari M.", date(2026, 7, 24)) == 30
        assert get_player_age("Sakkari M.", date(2026, 7, 25)) == 31
        assert get_player_age("Maria Sakkari", date(2026, 10, 5)) == 31  # live feeds' full names
        assert get_player_age("Wang X.", date(2026, 10, 5)) is None  # unmatched tennis-data name: never guessed
    finally:
        birthdates.load_birthdates.cache_clear()
        birthdates.birthdate_for.cache_clear()


# ------------------------------------------------------------------ Opta Power Rankings
@pytest.fixture
def opta_table(tmp_path, monkeypatch):
    from football_core.data import opta_power as op
    payload = [
        {"contestantName": "Arsenal", "contestantShortName": "Arsenal", "contestantClubName": "Arsenal FC", "currentRating": 100.0, "rank": 1, "tmcl": "eng"},
        {"contestantName": "Arsenal", "contestantShortName": "Arsenal", "contestantClubName": "Arsenal de Sarandí", "currentRating": 70.0, "rank": 900, "tmcl": "arg"},
        {"contestantName": "Union Saint-Gilloise", "contestantShortName": "Union SG", "contestantClubName": "Royale Union Saint-Gilloise", "currentRating": 91.4, "rank": 20, "tmcl": "bel"},
        {"contestantName": "Saint-Gilloise", "contestantShortName": "Union SG II", "contestantClubName": "Union Saint-Gilloise II", "currentRating": 60.2, "rank": 4000, "tmcl": "bel2"},
        {"contestantName": "NEC Nijmegen", "contestantShortName": "NEC", "contestantClubName": "NEC", "currentRating": 77.0, "rank": 700, "tmcl": "ned"},
        {"contestantName": "Galatasaray", "contestantShortName": "Galatasaray", "contestantClubName": "Galatasaray SK", "currentRating": 86.7, "rank": 63, "tmcl": "tur"},
        {"contestantName": "Team00", "contestantShortName": "Team00", "contestantClubName": "Team00", "currentRating": 90.0, "rank": 40, "tmcl": "eng"},
    ]
    path = tmp_path / "opta.csv"
    op.parse_rankings(payload, "2026-10-02").to_csv(path, index=False)
    monkeypatch.setattr(op, "RANKINGS_PATH", path)
    for cached in (op._clubs, op.load_power_rankings, op._token_index, op.club_rating):
        cached.cache_clear()
    yield op
    for cached in (op._clubs, op.load_power_rankings, op._token_index, op.club_rating):
        cached.cache_clear()


def test_opta_lookup_handles_namesakes_spellings_and_leagues(opta_table):
    op = opta_table
    assert op.club_rating("Arsenal") == (100.0, "eng")  # the higher-rated namesake
    assert op.club_rating("Arsenal", "arg") == (70.0, "arg")
    assert op.club_rating("Royale Union Saint-Gilloise") == (91.4, "bel")
    assert op.club_rating("St. Gilloise", "bel") == (91.4, "bel")  # football-data's abbreviation
    assert op.club_rating("Nijmegen") == (77.0, "ned")  # every word of the name appears
    assert op.club_rating("Galatasaray", "eng") is None  # not in that league
    assert op.club_rating("Nowhere United") is None


def test_opta_goal_scale_is_the_within_league_slope():
    from unittest import mock
    from football_core.data import opta_power as op
    ratings = {"A": (90.0, "x"), "B": (80.0, "x"), "C": (70.0, "x"), "F": (60.0, "x"),
               "D": (85.0, "y"), "E": (75.0, "y"), "G": (65.0, "y"), "H": (95.0, "y")}
    strengths = {"L1": {"A": 0.5, "B": -0.3, "C": -1.1, "F": -1.9, "Z": 9.0},  # Z unrated: ignored
                 "L2": {"D": 1.4, "E": 0.6, "G": -0.2, "H": 2.2}}  # 0.08 log-goals per point in both
    with mock.patch.object(op, "club_rating", lambda team, league_id=None: ratings.get(team)):
        assert op.goal_scale(strengths, min_clubs=8) == pytest.approx(0.08)
        assert op.goal_scale(strengths, min_clubs=30) is None


def test_birthdates_refresh_by_stored_query_date_not_file_time(tmp_path, monkeypatch):
    from tennis_core.data import birthdates
    path = tmp_path / "births.csv"
    monkeypatch.setattr(birthdates, "BIRTHDATES_PATH", path)
    queries = []
    monkeypatch.setattr(birthdates, "fetch_wikidata_people",
                        lambda: queries.append(1) or [_person("Maria Sakkari", "1995-07-25", tour="wta")])
    history = {"wta": pd.DataFrame({"Date": ["2020-01-01", "2025-01-01"], "Winner": ["Sakkari M.", "Sakkari M."],
                                    "Loser": ["Other X.", "Other X."]})}
    try:
        assert birthdates.update_birthdates(history, today=pd.Timestamp("2026-10-01")) == 1
        assert pd.read_csv(path)["queried"].tolist() == ["2026-10-01"]
        birthdates.update_birthdates(history, today=pd.Timestamp("2026-10-05"))  # file just written: still fresh
        assert len(queries) == 1
        birthdates.update_birthdates(history, today=pd.Timestamp("2026-10-09"))  # a week later
        assert len(queries) == 2
    finally:
        birthdates.load_birthdates.cache_clear()
        birthdates.birthdate_for.cache_clear()


def test_fotmob_requests_retry_dropped_connections_and_throttling(monkeypatch):
    import requests
    from football_core.data import fotmob_xg as fx
    monkeypatch.setattr(fx.time, "sleep", lambda s: None)
    ok = requests.Response(); ok.status_code = 200
    busy = requests.Response(); busy.status_code = 429
    answers = iter([requests.ConnectionError("dropped"), busy, ok])

    def fake_get(url, params=None, timeout=None):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(fx._SESSION, "get", fake_get)
    assert fx._get("https://www.fotmob.com/x") is ok
    monkeypatch.setattr(fx._SESSION, "get", lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("down")))
    with pytest.raises(requests.ConnectionError):
        fx._get("https://www.fotmob.com/x")


def test_dixon_coles_uses_the_xg_settings_only_where_most_matches_have_xg():
    from football_core.features.dixon_coles import DixonColesEngine
    engine = DixonColesEngine()
    weights = np.ones(10)
    covered = pd.DataFrame({"HxG": [1.0] * 6 + [np.nan] * 4, "AxG": [1.0] * 6 + [np.nan] * 4})
    sparse = pd.DataFrame({"HxG": [1.0] * 4 + [np.nan] * 6, "AxG": [1.0] * 4 + [np.nan] * 6})
    assert engine._settings_for(covered, weights) == (engine.XG_RIDGE, engine.XG_SOT_WEIGHT, engine.XG_WEIGHT)
    assert engine._settings_for(sparse, weights) == (engine.RIDGE, engine.SOT_WEIGHT, 0.0)


def test_oddsportal_btts_prices_join_by_learnt_team_names():
    from football_core.data.oddsportal import attach_btts_odds
    fd = pd.DataFrame({"Date": pd.to_datetime(["2025-08-02", "2025-08-09", "2025-08-16"]),
                       "HomeTeam": ["Club Brugge", "Genk", "Club Brugge"], "AwayTeam": ["Genk", "Club Brugge", "Genk"],
                       "FTHG": [2, 0, 1], "FTAG": [1, 0, 1]})
    op = pd.DataFrame({"date": ["2025-08-02", "2025-08-09"], "home_team": ["Club Brugge KV", "KRC Genk"],
                       "away_team": ["KRC Genk", "Club Brugge KV"], "home_goals": [2, 0], "away_goals": [1, 0],
                       "btts_yes": [1.6, 1.9], "btts_no": [2.2, 1.85]})
    out = attach_btts_odds(fd, "Belgium", btts=op)
    assert out["odds_btts_yes"].tolist()[:2] == [1.6, 1.9] and np.isnan(out["odds_btts_yes"].iloc[2])
