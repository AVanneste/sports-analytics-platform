"""+EV Belgian prices: each matched book price against Pinnacle's vig-free price for the same selection.

Pinnacle's board (sports_common/pinnacle.py) is grouped into complete markets (moneyline
home/draw/away, a total's over/under at one line, a spread's two sides) and de-vigged by the power
method; a Belgian price row (sports_common/belgian_board.py) of a matched event
(sports_common/matching.py) then has a fair probability and an EV.
"""
import json
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

from sports_common.betting import MAX_CREDIBLE_EV, devig_power, expected_value, kelly_fraction

MIN_EV = 0.02
MAX_ODDS = 6.0
WITHIN_HOURS = 36
# Pinnacle's max stake on the market: a low limit is a line Pinnacle itself does not trust yet.
MIN_LIMIT = {"Props": 100, "Soccer": 250, "Tennis": 200, "Basketball": 200, "Hockey": 200, "Volleyball": 100, "Handball": 100}
_FLIP = {"home": "away", "away": "home"}
DROP = 0.04  # a rise in Pinnacle's fair probability (4 points) within HISTORY_HOURS is a drop
HISTORY_HOURS = 6
REALERT_EV = 0.02  # a selection is alerted again only once its EV grew this much
MEMORY_HOURS = 12  # a sent selection is remembered this long past its start: tennis starts slip by hours


def _market_key(row: Dict) -> Tuple:
    """One complete market: the spread's key is the home line, so both sides share it."""
    line = row.get("line")
    if row["market"] == "spread" and line is not None and row["selection"] == "away":
        line = -line
    return row["event_id"], row["market"], row["period"], row.get("units"), row.get("side"), line


def _selection_key(row: Dict) -> Tuple:
    return row["event_id"], row["market"], row["period"], row.get("units"), row.get("side"), row.get("line"), row["selection"]


def fair_prices(pinnacle_rows: Iterable[Dict]) -> Dict[Tuple, Dict]:
    """{selection key: {"prob", "limit", "price"}} from every complete Pinnacle market."""
    markets: Dict[Tuple, List[Dict]] = {}
    for row in pinnacle_rows:
        markets.setdefault(_market_key(row), []).append(row)
    fair = {}
    for key, rows in markets.items():
        expected = 3 if key[1] == "moneyline" and any(r["selection"] == "draw" for r in rows) else 2
        if len(rows) != expected or len({r["selection"] for r in rows}) != expected:
            continue
        probs = devig_power([r["price"] for r in rows])
        if probs is None:
            continue
        for row, prob in zip(rows, probs):
            fair[_selection_key(row)] = {"prob": float(prob), "limit": row.get("limit"), "price": row["price"],
                                         "alternate": bool(row.get("alternate")), "outcomes": expected}
    return fair


def oriented(row: Dict, game_id, swapped: bool) -> Dict:
    """A book row re-keyed onto its Pinnacle game, home and away swapped back when the book lists
    them the other way round (a spread line belongs to its team, so it stays)."""
    out = {**row, "event_id": game_id}
    if swapped:
        out["selection"] = _FLIP.get(row["selection"], row["selection"])
        out["side"] = _FLIP.get(row.get("side"), row.get("side"))
    return out


def _book_outcomes(book_rows: Iterable[Dict]) -> Dict[Tuple, int]:
    """Number of outcomes of each (book, market): a 3-way book market (with a draw) must not be
    priced against a 2-way Pinnacle one (handball, ice hockey with overtime)."""
    count: Dict[Tuple, int] = {}
    for row in book_rows:
        key = (row["book"], _market_key(row))
        count[key] = count.get(key, 0) + 1
    return count


def misread_markets(book_rows: Iterable[Dict]) -> set:
    """(book, market key) of book markets whose sides add up to under 100%: no book prices below
    a zero margin, so such a market was read wrongly (another market under a familiar name)."""
    implied: Dict[Tuple, float] = {}
    for row in book_rows:
        key = (row["book"], _market_key(row))
        implied[key] = implied.get(key, 0.0) + 1 / row["price"]
    return {key for key, total in implied.items() if total < 1.0}


def find_edges(book_rows: Iterable[Dict], matches: Dict[Tuple, Tuple], fair: Dict[Tuple, Dict], games: Dict,
               min_ev: float = MIN_EV, now: Optional[datetime] = None, max_ev: float = MAX_CREDIBLE_EV,
               max_odds: float = MAX_ODDS, within_hours: float = WITHIN_HOURS,
               min_limit: Optional[Dict[str, float]] = None) -> List[Dict]:
    """Book prices with EV >= ``min_ev`` against Pinnacle, best first. ``games`` maps a Pinnacle
    event_id to its sport/league/start/home/away. Skipped: misread book markets, EV past MAX_CREDIBLE_EV (a mismatched
    market, not value), odds over MAX_ODDS, kick-off past WITHIN_HOURS, Pinnacle limit under MIN_LIMIT
    (each overridable by its argument)."""
    min_limit = MIN_LIMIT if min_limit is None else min_limit
    now = now or datetime.now(timezone.utc)
    book_rows = list(book_rows)
    misread = misread_markets(book_rows)
    outcomes = _book_outcomes(book_rows)
    edges = []
    for row in book_rows:
        match = matches.get((row["book"], row["event_id"]))
        if match is None or row["price"] > max_odds or (row["book"], _market_key(row)) in misread:
            continue
        game = games[match[0]]
        start = datetime.fromisoformat(str(game["start"]).replace("Z", "+00:00"))
        if not now < start <= now + timedelta(hours=within_hours):
            continue
        priced = oriented(row, *match)
        ref = fair.get(_selection_key(priced))
        floor = ({"player_prop": min_limit.get("Props", 100), "btts": min_limit.get("BTTS", 100)}.get(row["market"])
                 or min_limit.get(game["sport"], 250))  # Pinnacle caps props and BTTS at ~100
        if (ref is None or (ref["limit"] or 0) < floor
                or outcomes[(row["book"], _market_key(row))] != ref.get("outcomes", outcomes[(row["book"], _market_key(row))])):
            continue
        ev = expected_value(ref["prob"], row["price"])
        if not min_ev <= ev < max_ev:
            continue
        edges.append({**priced, "sport": game["sport"], "league": game.get("league"), "start": game["start"],
                      "home": game["home"], "away": game["away"], "book_event_id": row["event_id"],
                      "fair_prob": ref["prob"], "fair_odds": round(1 / ref["prob"], 3), "pinnacle_price": ref["price"],
                      "limit": ref["limit"], "ev": ev, "stake": kelly_fraction(ref["prob"], row["price"])})
    return sorted(edges, key=lambda e: e["ev"], reverse=True)


def find_arbitrage(book_rows: Iterable[Dict], matches: Dict[Tuple, Tuple], games: Dict,
                   min_roi: float = 0.0, max_roi: float = 0.25, now: Optional[datetime] = None,
                   within_hours: float = WITHIN_HOURS, total_stake: float = 100.0) -> List[Dict]:
    """2-way and 3-way surebets across matched books: markets where sum(1 / best_price) < 1.0,
    with Dutching stakes summing to ``total_stake``, sorted by ROI descending."""
    now = now or datetime.now(timezone.utc)
    book_rows = list(book_rows)
    misread = misread_markets(book_rows)
    outcomes = _book_outcomes(book_rows)
    by_market: Dict[Tuple, Dict[str, Dict]] = {}
    for row in book_rows:
        match = matches.get((row["book"], row["event_id"]))
        if match is None or (row["book"], _market_key(row)) in misread:
            continue
        game = games.get(match[0])
        if game is None:
            continue
        start = datetime.fromisoformat(str(game["start"]).replace("Z", "+00:00"))
        if not now < start <= now + timedelta(hours=within_hours):
            continue
        priced = oriented(row, *match)
        mkey = _market_key(priced)
        sel = priced["selection"]
        best = by_market.setdefault(mkey, {}).get(sel)
        if best is None or priced["price"] > best["price"]:
            by_market[mkey][sel] = {**priced, "sport": game["sport"], "league": game.get("league"),
                                    "start": game["start"], "home": game["home"], "away": game["away"],
                                    "book_outcomes": outcomes[(row["book"], _market_key(row))]}
    arbs = []
    for mkey, legs_map in by_market.items():
        expected = 3 if mkey[1] == "moneyline" and "draw" in legs_map else 2
        if len(legs_map) != expected:
            continue
        legs = list(legs_map.values())
        if any(leg["book_outcomes"] != expected for leg in legs):
            continue
        implied = sum(1.0 / leg["price"] for leg in legs)
        if implied >= 1.0:
            continue
        roi = 1.0 / implied - 1.0
        if not min_roi <= roi <= max_roi:
            continue
        first = legs[0]
        dutch_legs = [{"selection": leg["selection"], "book": leg["book"], "price": leg["price"],
                       "line": leg.get("line"), "url": leg.get("url"),
                       "stake": round(total_stake * (1.0 / leg["price"]) / implied, 2)} for leg in legs]
        arbs.append({"event_id": first["event_id"], "sport": first["sport"], "league": first["league"],
                     "start": first["start"], "home": first["home"], "away": first["away"],
                     "market": first["market"], "period": first["period"], "units": first.get("units"),
                     "side": first.get("side"), "line": mkey[5], "roi": roi,
                     "profit": round(total_stake * roi, 2), "implied": round(implied, 4), "legs": dutch_legs})
    return sorted(arbs, key=lambda a: a["roi"], reverse=True)


def find_middles(book_rows: Iterable[Dict], matches: Dict[Tuple, Tuple], games: Dict,
                 min_hold: float = -0.05, max_hold: float = 0.25, now: Optional[datetime] = None,
                 within_hours: float = WITHIN_HOURS) -> List[Dict]:
    """Total and spread middles across matched books (e.g., Over 2.5 + Under 3.0, or Home +3.5 + Away -2.5),
    sorted by hold descending then line gap descending."""
    now = now or datetime.now(timezone.utc)
    book_rows = list(book_rows)
    misread = misread_markets(book_rows)
    grouped: Dict[Tuple, List[Dict]] = {}
    for row in book_rows:
        if row["market"] not in ("total", "spread") or row.get("line") is None:
            continue
        match = matches.get((row["book"], row["event_id"]))
        if match is None or (row["book"], _market_key(row)) in misread:
            continue
        game = games.get(match[0])
        if game is None:
            continue
        start = datetime.fromisoformat(str(game["start"]).replace("Z", "+00:00"))
        if not now < start <= now + timedelta(hours=within_hours):
            continue
        priced = oriented(row, *match)
        gkey = (priced["event_id"], priced["market"], priced["period"], priced.get("units"), priced.get("side"))
        grouped.setdefault(gkey, []).append({**priced, "sport": game["sport"], "league": game.get("league"),
                                            "start": game["start"], "home": game["home"], "away": game["away"]})
    middles = []
    for gkey, rows in grouped.items():
        market = gkey[1]
        side_a_name, side_b_name = ("over", "under") if market == "total" else ("home", "away")
        best_a: Dict[float, Dict] = {}
        best_b: Dict[float, Dict] = {}
        for r in rows:
            target = best_a if r["selection"] == side_a_name else best_b if r["selection"] == side_b_name else None
            if target is not None and (r["line"] not in target or r["price"] > target[r["line"]]["price"]):
                target[r["line"]] = r
        for line_a, leg_a in best_a.items():
            for line_b, leg_b in best_b.items():
                gap = (line_b - line_a) if market == "total" else (line_a + line_b)
                if gap <= 0:
                    continue
                implied = 1.0 / leg_a["price"] + 1.0 / leg_b["price"]
                hold = 1.0 / implied - 1.0
                if not min_hold <= hold <= max_hold:
                    continue
                middles.append({"event_id": leg_a["event_id"], "sport": leg_a["sport"], "league": leg_a["league"],
                                "start": leg_a["start"], "home": leg_a["home"], "away": leg_a["away"],
                                "market": market, "period": leg_a["period"], "units": leg_a.get("units"),
                                "side": leg_a.get("side"), "gap": round(gap, 2), "hold": hold,
                                "legs": [{"selection": leg_a["selection"], "line": line_a, "book": leg_a["book"],
                                          "price": leg_a["price"], "url": leg_a.get("url")},
                                         {"selection": leg_b["selection"], "line": line_b, "book": leg_b["book"],
                                          "price": leg_b["price"], "url": leg_b.get("url")}]})
    return sorted(middles, key=lambda m: (m["hold"], m["gap"]), reverse=True)


def selection_key(row: Dict) -> Tuple:
    """Identifies a selection (event, market, period, units, side, line, selection) across rows."""
    return _selection_key(row)


def selection_id(key: Tuple) -> str:
    return json.dumps(list(key))


def track_drops(history: Dict[str, List], fair: Dict[Tuple, Dict], games: Iterable, now: datetime) -> Dict[Tuple, float]:
    """Update ``history`` ({selection id: [[unix time, fair prob], ...]}, last HISTORY_HOURS, main
    lines of ``games`` only, a point stored when the probability moved) and return
    {selection key: probability before the drop} for selections whose fair probability rose by
    DROP or more over that window."""
    games, ts = set(games), now.timestamp()
    cutoff = ts - HISTORY_HOURS * 3600
    drops = {}
    for key, ref in fair.items():
        if ref["alternate"] or key[0] not in games:
            continue
        sid = selection_id(key)
        points = [p for p in history.get(sid, []) if p[0] >= cutoff]
        if points and ref["prob"] - min(p[1] for p in points) >= DROP:
            drops[key] = min(p[1] for p in points)
        if not points or abs(points[-1][1] - ref["prob"]) >= 0.005:
            points.append([ts, round(ref["prob"], 4)])
        history[sid] = points
    for sid in [sid for sid, points in history.items() if not points or points[-1][0] < cutoff]:
        del history[sid]
    return drops


DROP_MIN_EV = 0.02  # a drop the book pays under this lost 1.5% at the close (892 alerts, Oct-Nov 2026); above it +1.5%


def select_alerts(edges: Iterable[Dict], drops: Dict[Tuple, float], sent: Dict[str, Dict], min_ev: float = MIN_EV,
                  now: Optional[datetime] = None, drop_min_ev: float = DROP_MIN_EV) -> List[Dict]:
    """One alert per selection (its best book price, with every book paying it; the best line only
    among a market's lines) that is +EV by
    ``min_ev`` or a Pinnacle drop the books still pay by ``drop_min_ev``, unless already sent at an EV within
    REALERT_EV. Records what it returns in ``sent`` and forgets games MEMORY_HOURS after their start
    (forgetting them at the start re-alerted every delayed tennis match as new: 26 of 95 alerts sent 13-20 Nov)."""
    now = now or datetime.now(timezone.utc)
    forget = now - timedelta(hours=MEMORY_HOURS)
    for sid in [sid for sid, s in sent.items() if datetime.fromisoformat(s["start"].replace("Z", "+00:00")) <= forget]:
        del sent[sid]
    best: Dict[Tuple, Dict] = {}
    for e in edges:
        key = _selection_key(e)
        if e["ev"] < min_ev and (key not in drops or e["ev"] < drop_min_ev):
            continue
        group = best.setdefault(key, {**e, "books": {}, "dropped_from": drops.get(key)})
        group["books"][e["book"]] = e["price"]
        if e["price"] > group["price"]:
            group.update({k: e[k] for k in ("book", "price", "ev", "stake", "edge", "book_move", "url", "outcome_id", "odd_uuid", "sbv")
                          if k in e})  # the best price's book, link and ids for its bet slip
    by_line: Dict[Tuple, Tuple] = {}  # one line per market and team: "-2.5" over "-1.5" and "-3.5" when its EV is best
    for key, alert in best.items():
        market = key[:5] + key[6:]
        if market not in by_line or alert["ev"] > by_line[market][1]["ev"]:
            by_line[market] = (key, alert)
    alerts = []
    for key, alert in by_line.values():
        previous = sent.get(selection_id(key))
        if previous and alert["ev"] < previous["ev"] + REALERT_EV:
            continue
        sent[selection_id(key)] = {"ev": alert["ev"], "start": alert["start"]}
        alerts.append(alert)
    return sorted(alerts, key=lambda a: a["ev"], reverse=True)


ALERT_COLUMNS = ("captured_at", "sport", "league", "start", "home", "away", "market", "period", "units", "side", "line",
                 "selection", "book", "price", "books", "fair_prob", "ev", "stake", "limit", "dropped_from",
                 "close_prob", "ev_at_close", "sent", "edge", "book_move", "pin_move", "gone_after", "napoleon_id")

MOVE_FLOOR = -0.10   # book prices kept for the next run's moves: EV against Pinnacle at least this
MOVE_MAX_GAP = 15    # minutes: an older previous run gives no move


def book_prices(book_rows: Iterable[Dict], matches: Dict[Tuple, Tuple]) -> Dict[Tuple, float]:
    """{(selection key on the Pinnacle game, book): price} for every matched book row."""
    out = {}
    for row in book_rows:
        match = matches.get((row["book"], row["event_id"]))
        if match is not None:
            out[(_selection_key(oriented(row, *match)), row["book"])] = row["price"]
    return out


def track_moves(memory: Dict, prices: Dict[Tuple, float], fair: Dict[Tuple, Dict], edges: Iterable[Dict], now: datetime) -> None:
    """Set ``book_move`` (the book's price change, 0.05 = lengthened 5%) and ``pin_move`` (the change in
    Pinnacle's fair probability) on each edge since the previous run, None when that run is older than
    MOVE_MAX_GAP minutes or did not have the selection; then remember this run's prices in ``memory``."""
    previous = memory.get("prices", {}) if now.timestamp() - memory.get("at", 0) <= MOVE_MAX_GAP * 60 else {}
    for e in edges:
        old = previous.get(selection_id(_selection_key(e) + (e["book"],)))
        e["book_move"] = round(e["price"] / old[0] - 1, 4) if old else None
        e["pin_move"] = round(e["fair_prob"] - old[1], 4) if old else None
    keep = {}
    for (key, book), price in prices.items():
        ref = fair.get(key)
        if ref and ref["prob"] * price - 1 >= MOVE_FLOOR:
            keep[selection_id(key + (book,))] = [price, round(ref["prob"], 4)]
    memory.update(at=now.timestamp(), prices=keep)


def track_closing(open_alerts: Dict[str, Dict], sent: Iterable[Dict], fair: Dict[Tuple, Dict], now: datetime,
                  prices: Optional[Dict[Tuple, float]] = None, starts: Optional[Dict] = None) -> List[Dict]:
    """Follow every sent alert to kick-off: ``open_alerts`` (kept in the state) gets the newly
    ``sent`` ones, each open alert's ``close_prob`` becomes Pinnacle's current fair probability
    while its game has not started (the last one seen is the closing price), and alerts whose game
    started are returned as ALERT_COLUMNS rows with their EV at the close (the CLV) and dropped.
    With this run's book ``prices`` (``book_prices``), ``gone_after`` records the minutes until the alerted
    book first stopped paying the alerted price (only judged when that book returned prices this run).
    ``starts`` ({Pinnacle game id: start}) moves an open alert's start when Pinnacle postpones the game, so a
    delayed match (tennis "not before" times) is closed at its real start, not hours early."""
    books_seen = {book for _, book in prices} if prices else set()
    stamp = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    for a in sent:
        row = {c: a.get(c) for c in ALERT_COLUMNS if c not in ("captured_at", "close_prob", "ev_at_close")}
        open_alerts[f"{selection_id(_selection_key(a))}@{stamp}"] = {
            **row, "event_id": a["event_id"], "captured_at": stamp, "books": json.dumps(a.get("books") or {}), "close_prob": None,
            "url": a.get("url")}  # the best book's match page (shown in the app, not archived)
    closed = []
    when = lambda s: datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    for alert_id, a in list(open_alerts.items()):
        latest = (starts or {}).get(a["event_id"])
        if latest and when(latest) > when(a["start"]):
            a["start"] = latest
        if when(a["start"]) > now:
            ref = fair.get(_selection_key(a))
            if ref:
                a["close_prob"] = round(ref["prob"], 4)
            if a.get("gone_after") is None and a["book"] in books_seen and prices.get((_selection_key(a), a["book"]), 0) < a["price"]:
                captured = datetime.fromisoformat(a["captured_at"].replace("Z", "+00:00"))
                a["gone_after"] = round((now - captured).total_seconds() / 60, 1)
            continue
        close = a.get("close_prob")
        closed.append({**{c: a.get(c) for c in ALERT_COLUMNS},
                       "ev_at_close": round(a["price"] * close - 1, 4) if close else None})
        del open_alerts[alert_id]
    return closed


def web_payload(open_alerts: Dict[str, Dict], closed: List[Dict], now: datetime) -> Dict:
    """The app's Alerts tab: open alerts with their EV now (alert price against Pinnacle's latest
    fair price) and the closed alerts' CLV, overall and by sport, market, book and kind."""
    latest: Dict[Tuple, Dict] = {}  # a re-alerted selection (its EV grew) shows once, as last sent
    for a in open_alerts.values():
        if a.get("sent") is False:  # collected for learning, not sent to the user
            continue
        key = tuple(a.get(k) for k in ("event_id", "home", "market", "period", "units", "side", "line", "selection"))
        if key not in latest or a["captured_at"] > latest[key]["captured_at"]:
            latest[key] = a
    open_rows = []
    for a in latest.values():
        prob = a.get("close_prob") or a.get("fair_prob")
        open_rows.append({**{k: a.get(k) for k in ALERT_COLUMNS if k not in ("close_prob", "ev_at_close")},
                          "books": json.loads(a["books"]) if isinstance(a.get("books"), str) else a.get("books"),
                          "fair_prob_now": prob, "ev_now": round(a["price"] * prob - 1, 4) if prob else None, "url": a.get("url")})
    done = [r for r in closed if r.get("ev_at_close") not in (None, "") and r.get("sent") not in (False, "False")]

    def summary(rows: List[Dict]) -> Dict:
        if not rows:
            return {"alerts": 0}
        ev_sent = [float(r["ev"]) for r in rows]
        ev_close = [float(r["ev_at_close"]) for r in rows]
        pnl = [float(r["pnl"]) for r in rows if r.get("pnl") not in (None, "")]
        return {"alerts": len(rows), "ev_sent_pct": round(100 * sum(ev_sent) / len(rows), 2),
                "ev_close_pct": round(100 * sum(ev_close) / len(rows), 2),
                "beat_close_pct": round(100 * sum(e > 0 for e in ev_close) / len(rows), 1),
                "settled": len(pnl), "roi_pct": round(100 * sum(pnl) / len(pnl), 1) if pnl else None}

    def by(field) -> List[Dict]:
        groups: Dict[str, List[Dict]] = {}
        for r in done:
            groups.setdefault(field(r), []).append(r)
        return sorted(({"group": g, **summary(rows)} for g, rows in groups.items()), key=lambda x: -x["alerts"])

    market = lambda r: r["market"] + (f" ({str(r['units']).lower()})" if r.get("units") not in (None, "", "nan") else "")
    return {"generated_at": now.isoformat(timespec="seconds"),
            "open": sorted(open_rows, key=lambda r: r["start"]),
            "summary": summary(done),
            "by_sport": by(lambda r: r["sport"]), "by_market": by(market), "by_book": by(lambda r: r["book"]),
            "by_kind": by(lambda r: "drop" if r.get("dropped_from") not in (None, "", "nan") else "ev"),
            "recent": sorted(done, key=lambda r: r["start"], reverse=True)[:150]}
