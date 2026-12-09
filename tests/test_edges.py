from datetime import datetime, timezone

from sports_common.betting import devig, devig_power
from sports_common.edges import fair_prices, find_edges

NOW = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
GAMES = {1: {"sport": "Soccer", "league": "Belgium - Pro League", "start": "2026-10-12T18:45:00Z", "home": "Union SG", "away": "Genk"}}


def test_devig_power_sums_to_one_and_shades_longshots():
    odds = [1.5, 4.2, 7.0]
    power, mult = devig_power(odds), devig(odds)
    assert abs(power.sum() - 1) < 1e-9
    assert power[2] < mult[2] and power[0] > mult[0]
    assert devig_power([1.0, 2.0]) is None


def pin(selection, price, market="moneyline", line=None, limit=1000):
    return {"event_id": 1, "market": market, "period": 0, "units": None, "side": None, "line": line,
            "selection": selection, "price": price, "limit": limit}


def book(selection, price, event_id="x", market="moneyline", line=None, name="napoleon"):
    return {"book": name, "event_id": event_id, "market": market, "period": 0, "units": None, "side": None,
            "line": line, "selection": selection, "price": price}


def test_find_edges_prices_against_vig_free_pinnacle():
    fair = fair_prices([pin("home", 2.0), pin("draw", 3.6), pin("away", 3.9),
                        pin("home", 1.95, "spread", -0.25), pin("away", 1.95, "spread", 0.25)])
    rows = [book("home", 2.2), book("draw", 3.3), book("away", 3.5),
            book("home", 2.1, market="spread", line=-0.25), book("away", 1.8, market="spread", line=0.25)]
    edges = find_edges(rows, {("napoleon", "x"): (1, False)}, fair, GAMES, now=NOW)
    assert [(e["market"], e["selection"], e["price"]) for e in edges] == [("moneyline", "home", 2.2), ("spread", "home", 2.1)]
    assert edges[0]["ev"] > 0.02 and edges[0]["home"] == "Union SG"


def test_find_edges_swaps_home_away_and_skips_misread_or_thin_markets():
    fair = fair_prices([pin("home", 1.9), pin("away", 1.9)])
    swapped = [book("home", 1.75, "s"), book("away", 2.1, "s")]  # the book lists Genk first: its "away" is Union SG
    edge, = find_edges(swapped, {("napoleon", "s"): (1, True)}, fair, GAMES, now=NOW)
    assert edge["selection"] == "home" and edge["price"] == 2.1
    misread = [book("home", 2.1, "m"), book("away", 2.1, "m")]  # 95% implied: not this market
    assert find_edges(misread, {("napoleon", "m"): (1, False)}, fair, GAMES, now=NOW) == []
    thin = fair_prices([pin("home", 1.9, limit=100), pin("away", 1.9, limit=100)])
    assert find_edges(swapped, {("napoleon", "s"): (1, True)}, thin, GAMES, now=NOW) == []


def test_track_drops_flags_a_shortening_main_line_only():
    from sports_common.edges import track_drops
    history, t0 = {}, datetime(2026, 10, 12, 10, 0, tzinfo=timezone.utc)
    key, alt = (1, "moneyline", 0, None, None, None, "home"), (1, "spread", 0, None, None, -2.5, "home")
    ref = lambda p, alternate=False: {"prob": p, "limit": 1000, "price": 1 / p, "alternate": alternate}
    assert track_drops(history, {key: ref(0.50), alt: ref(0.30, True)}, {1}, t0) == {}
    assert len(history) == 1  # alternate lines are not tracked
    later = t0.replace(hour=12)
    assert track_drops(history, {key: ref(0.55)}, {1}, later) == {key: 0.50}
    assert track_drops(history, {key: ref(0.55)}, {1}, t0.replace(hour=17)) == {}  # the 0.50 point is past 6h


def test_select_alerts_groups_books_and_does_not_repeat():
    from sports_common.edges import select_alerts
    base = {"event_id": 1, "market": "moneyline", "period": 0, "units": None, "side": None, "line": None,
            "selection": "home", "start": "2026-10-12T18:45:00Z", "stake": 0.01}
    edges = [{**base, "book": "unibet", "price": 2.10, "ev": 0.03}, {**base, "book": "napoleon", "price": 2.20, "ev": 0.08},
             {**base, "selection": "draw", "book": "napoleon", "price": 3.3, "ev": 0.005}]
    sent = {}
    alert, = select_alerts(edges, {}, sent, now=NOW)
    assert (alert["book"], alert["price"], alert["books"]) == ("napoleon", 2.2, {"unibet": 2.1, "napoleon": 2.2})
    assert select_alerts(edges, {}, sent, now=NOW) == []  # already sent at this EV
    draw_key = (1, "moneyline", 0, None, None, None, "draw")
    dropped, = select_alerts(edges, {draw_key: 0.25}, sent, now=NOW, drop_min_ev=0.0)  # under min EV, but Pinnacle dropped it
    assert dropped["selection"] == "draw" and dropped["dropped_from"] == 0.25
    select_alerts([], {}, sent, now=datetime(2026, 10, 13, tzinfo=timezone.utc))
    assert len(sent) == 2  # kept a while past kick-off: postponed games must not be alerted again
    select_alerts([], {}, sent, now=datetime(2026, 10, 13, 7, tzinfo=timezone.utc))
    assert sent == {}  # forgotten MEMORY_HOURS after kick-off


def test_select_alerts_keeps_the_best_line_of_a_market():
    from sports_common.edges import select_alerts
    spread = lambda line, ev: {"event_id": 1, "market": "spread", "period": 0, "units": None, "side": None, "line": line,
                               "selection": "away", "start": "2026-10-12T18:45:00Z", "stake": 0.01, "book": "unibet",
                               "price": 1.9, "ev": ev}
    alert, = select_alerts([spread(-1.5, 0.05), spread(-2.5, 0.07), spread(-3.5, 0.06)], {}, {}, now=NOW)
    assert alert["line"] == -2.5


def test_track_closing_follows_the_fair_price_to_kick_off():
    from sports_common.edges import ALERT_COLUMNS, track_closing
    key = (1, "moneyline", 0, None, None, None, "home")
    alert = {"event_id": 1, "market": "moneyline", "period": 0, "units": None, "side": None, "line": None,
             "selection": "home", "start": "2026-10-12T18:45:00Z", "book": "napoleon", "price": 2.2, "books": {"napoleon": 2.2},
             "fair_prob": 0.48, "ev": 0.056, "stake": 0.01, "limit": 1000, "sport": "Soccer", "home": "Union SG", "away": "Genk"}
    fair = lambda p: {key: {"prob": p, "limit": 1000, "price": 1 / p, "alternate": False}}
    open_alerts = {}
    assert track_closing(open_alerts, [alert], fair(0.48), NOW) == []
    assert track_closing(open_alerts, [], fair(0.50), NOW.replace(hour=18, minute=40)) == []  # last look before kick-off
    row, = track_closing(open_alerts, [], {}, NOW.replace(hour=18, minute=50))
    assert set(row) == set(ALERT_COLUMNS) and open_alerts == {}
    assert (row["close_prob"], row["ev_at_close"], row["captured_at"]) == (0.5, 0.1, "2026-10-12T12:00:00Z")


def test_three_way_book_market_is_not_priced_against_two_way_pinnacle():
    fair = fair_prices([pin("home", 1.9), pin("away", 1.9)])  # Pinnacle: 2-way (handball, hockey incl. OT)
    three_way = [book("home", 2.4, "h"), book("draw", 8.0, "h"), book("away", 2.4, "h")]
    assert find_edges(three_way, {("napoleon", "h"): (1, False)}, fair, GAMES, now=NOW) == []


def test_web_payload_open_ev_now_and_clv_summary():
    from sports_common.edges import web_payload
    open_alerts = {"a": {"sport": "Soccer", "start": "2026-10-12T18:45:00Z", "home": "Union SG", "away": "Genk",
                         "market": "moneyline", "selection": "home", "book": "napoleon", "price": 2.2, "ev": 0.056,
                         "fair_prob": 0.48, "close_prob": 0.5, "books": '{"napoleon": 2.2}'}}
    closed = [{"sport": "Soccer", "market": "total", "units": "Corners", "book": "napoleon", "ev": 0.05, "ev_at_close": 0.03,
               "dropped_from": None, "start": "2026-10-11T18:00:00Z"},
              {"sport": "Tennis", "market": "moneyline", "units": None, "book": "unibet", "ev": 0.03, "ev_at_close": -0.01,
               "dropped_from": 0.4, "start": "2026-10-11T12:00:00Z"}]
    p = web_payload(open_alerts, closed, NOW)
    assert p["open"][0]["ev_now"] == 0.1 and p["open"][0]["books"] == {"napoleon": 2.2}
    assert p["summary"] == {"alerts": 2, "ev_sent_pct": 4.0, "ev_close_pct": 1.0, "beat_close_pct": 50.0,
                            "settled": 0, "roi_pct": None}
    settled = web_payload({}, [{**closed[0], "pnl": 0.8}, {**closed[1], "pnl": -1.0}], NOW)["summary"]
    assert (settled["settled"], settled["roi_pct"]) == (2, -10.0)
    assert {g["group"] for g in p["by_market"]} == {"total (corners)", "moneyline"}
    assert {g["group"] for g in p["by_kind"]} == {"ev", "drop"}


def test_web_payload_shows_a_realerted_selection_once():
    from sports_common.edges import web_payload
    a = {"event_id": 1, "sport": "Soccer", "start": "2026-10-12T18:45:00Z", "home": "Union SG", "away": "Genk",
         "market": "moneyline", "period": 0, "units": None, "side": None, "line": None, "selection": "home",
         "book": "napoleon", "price": 2.2, "ev": 0.05, "fair_prob": 0.48, "close_prob": 0.48, "books": "{}"}
    p = web_payload({"x@1": {**a, "captured_at": "2026-10-12T10:00:00Z"},
                     "x@2": {**a, "captured_at": "2026-10-12T11:00:00Z", "ev": 0.08, "price": 2.3}}, [], NOW)
    assert len(p["open"]) == 1 and p["open"][0]["ev"] == 0.08


def test_drop_alert_needs_its_own_minimum_ev():
    from sports_common.edges import select_alerts
    e = {"event_id": 1, "market": "moneyline", "period": 0, "units": None, "side": None, "line": None, "selection": "home",
         "start": "2026-10-12T18:45:00Z", "stake": 0.01, "book": "napoleon", "price": 2.0, "ev": 0.01}
    key = (1, "moneyline", 0, None, None, None, "home")
    assert select_alerts([e], {key: 0.4}, {}, min_ev=0.04, now=NOW) == []
    assert len(select_alerts([{**e, "ev": 0.025}], {key: 0.4}, {}, min_ev=0.04, now=NOW)) == 1


def test_moves_compare_with_the_previous_run_and_lifetime_ends_when_the_price_shortens():
    from datetime import timedelta
    from sports_common.edges import track_closing, track_moves
    key = (1, "moneyline", 0, None, None, None, "home")
    fair = lambda p: {key: {"prob": p, "limit": 1000, "price": 1 / p, "alternate": False}}
    edge = lambda price, p: {"event_id": 1, "market": "moneyline", "period": 0, "units": None, "side": None, "line": None,
                             "selection": "home", "book": "napoleon", "price": price, "fair_prob": p}
    memory = {}
    first = [edge(2.0, 0.50)]
    track_moves(memory, {(key, "napoleon"): 2.0}, fair(0.50), first, NOW)
    assert first[0]["book_move"] is None and first[0]["pin_move"] is None      # nothing to compare with yet
    second = [edge(2.2, 0.48)]
    track_moves(memory, {(key, "napoleon"): 2.2}, fair(0.48), second, NOW + timedelta(minutes=5))
    assert (second[0]["book_move"], second[0]["pin_move"]) == (0.1, -0.02)   # book lengthened 10%, Pinnacle eased 2 points
    late = [edge(2.2, 0.48)]
    track_moves(memory, {(key, "napoleon"): 2.2}, fair(0.48), late, NOW + timedelta(minutes=30))
    assert late[0]["book_move"] is None                                         # previous run too old to call it a move

    alert = {**edge(2.2, 0.48), "start": "2026-10-12T18:45:00Z", "books": {"napoleon": 2.2}, "ev": 0.056, "stake": 0.01,
             "limit": 1000, "sport": "Soccer", "home": "A", "away": "B"}
    open_alerts = {}
    track_closing(open_alerts, [alert], fair(0.48), NOW, {(key, "napoleon"): 2.2})
    track_closing(open_alerts, [], fair(0.48), NOW + timedelta(minutes=5), {(key, "unibet"): 2.0})       # Napoleon not read: not judged
    track_closing(open_alerts, [], fair(0.48), NOW + timedelta(minutes=10), {(key, "napoleon"): 2.25})  # still paid (better)
    assert next(iter(open_alerts.values()))["gone_after"] is None
    track_closing(open_alerts, [], fair(0.50), NOW + timedelta(minutes=15), {(key, "napoleon"): 2.1})
    track_closing(open_alerts, [], fair(0.50), NOW + timedelta(minutes=20), {(key, "napoleon"): 2.3})   # first time it went counts
    row, = track_closing(open_alerts, [], {}, NOW.replace(hour=18, minute=50), {})
    assert row["gone_after"] == 15.0


def test_postponed_game_stays_open_and_is_not_alerted_again():
    from datetime import timedelta
    from sports_common.edges import select_alerts, track_closing
    key = (1, "moneyline", 0, None, None, None, "home")
    fair = lambda p: {key: {"prob": p, "limit": 1000, "price": 1 / p, "alternate": False}}
    edge = lambda start: {"event_id": 1, "market": "moneyline", "period": 0, "units": None, "side": None, "line": None, "selection": "home",
                          "book": "napoleon", "price": 2.2, "ev": 0.06, "stake": 0.01, "start": start, "fair_prob": 0.48, "limit": 1000,
                          "sport": "Tennis", "home": "Velcz", "away": "Jirousek"}
    sent, open_alerts = {}, {}
    first = select_alerts([edge("2026-10-12T16:30:00Z")], {}, sent, now=NOW)
    track_closing(open_alerts, first, fair(0.48), NOW, starts={1: "2026-10-12T16:30:00Z"})
    later = NOW.replace(hour=17)                                   # past the old start; Pinnacle now says 19:30
    assert select_alerts([edge("2026-10-12T19:30:00Z")], {}, sent, now=later) == []          # remembered: no repeat
    assert track_closing(open_alerts, [], fair(0.52), later, starts={1: "2026-10-12T19:30:00Z"}) == []  # still open
    row, = track_closing(open_alerts, [], {}, NOW.replace(hour=19, minute=35), starts={})
    assert row["start"] == "2026-10-12T19:30:00Z" and row["close_prob"] == 0.52           # closed at the real start
    assert select_alerts([edge("2026-10-13T09:00:00Z")], {}, sent, now=NOW + timedelta(hours=20)) != []  # forgotten later


def test_training_drops_bets_archived_with_two_starts():
    import pandas as pd
    from sports_common.edge_score import moved_start
    base = {"sport": "Tennis", "home": "A", "away": "B", "market": "total", "period": "0", "units": "Games", "side": "", "line": "20.5",
            "selection": "under", "book": "napoleon"}
    df = pd.DataFrame([{**base, "start": "16:30"}, {**base, "start": "17:30"}, {**base, "selection": "over", "start": "16:30"}])
    assert list(moved_start(df)) == [True, True, False]
    df["units"] = [None, None, float("nan")]                       # moneylines have no units: must not crash
    assert list(moved_start(df)) == [True, True, False]


def test_find_arbitrage_detects_surebets_and_dutching_stakes():
    from sports_common.edges import find_arbitrage
    rows = [
        book("over", 2.15, "n1", market="total", line=2.5, name="napoleon"),
        book("under", 1.75, "n1", market="total", line=2.5, name="napoleon"),
        book("over", 1.80, "u1", market="total", line=2.5, name="unibet"),
        book("under", 2.10, "u1", market="total", line=2.5, name="unibet"),
    ]
    matches = {("napoleon", "n1"): (1, False), ("unibet", "u1"): (1, False)}
    arb, = find_arbitrage(rows, matches, GAMES, now=NOW, total_stake=100.0)
    assert arb["market"] == "total" and arb["roi"] > 0.05
    assert round(sum(leg["stake"] for leg in arb["legs"]), 2) == 100.0
    assert {leg["book"] for leg in arb["legs"]} == {"napoleon", "unibet"}


def test_find_middles_detects_total_and_spread_middles():
    from sports_common.edges import find_middles
    rows = [
        book("over", 1.95, "n1", market="total", line=2.5, name="napoleon"),
        book("under", 1.85, "n1", market="total", line=2.5, name="napoleon"),
        book("over", 1.70, "u1", market="total", line=3.5, name="unibet"),
        book("under", 2.10, "u1", market="total", line=3.5, name="unibet"),
        book("home", 1.95, "n1", market="spread", line=3.5, name="napoleon"),
        book("away", 1.85, "n1", market="spread", line=-3.5, name="napoleon"),
        book("home", 1.80, "u1", market="spread", line=2.5, name="unibet"),
        book("away", 2.00, "u1", market="spread", line=-2.5, name="unibet"),
    ]
    matches = {("napoleon", "n1"): (1, False), ("unibet", "u1"): (1, False)}
    middles = find_middles(rows, matches, GAMES, now=NOW)
    assert len(middles) == 2
    assert {(m["market"], m["gap"]) for m in middles} == {("total", 1.0), ("spread", 1.0)}


def test_match_events_reuses_cache_when_game_still_present():
    from sports_common.matching import match_events
    events = [{"book": "napoleon", "event_id": "n1", "sport": "Soccer", "start": "2026-10-12T18:45:00Z", "home": "Union SG", "away": "Genk"}]
    games = [{**GAMES[1], "event_id": 1}]
    cache = {}
    assert match_events(events, games, cache=cache) == {("napoleon", "n1"): (1, False)}
    assert ("napoleon", "n1") in cache
    # Even if team names were altered, cached pairing is reused while game_id 1 is in games
    corrupted = [{**events[0], "home": "Completely Different", "away": "Unknown"}]
    assert match_events(corrupted, games, cache=cache) == {("napoleon", "n1"): (1, False)}
