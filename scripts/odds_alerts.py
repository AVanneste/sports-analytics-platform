"""+EV alerts: Belgian book prices that beat Pinnacle's vig-free price (run by .github/workflows/odds_alerts.yml).

    python scripts/odds_alerts.py [--dry-run] [--min-ev 0.02] [--napoleon-hours 6] [--state alerts_state.json.gz]
                                  [--archive odds_archive/snapshots/alerts]

Sends to Telegram one alert per selection a Belgian book prices +EV, or still prices at or above
Pinnacle's fair price after Pinnacle dropped it (``sports_common.edges.DROP``). The state file
(kept between runs by the workflow's cache) holds Pinnacle's recent fair prices and what was sent.
What is alerted is set in alerts_settings.json (repository root; edit it on GitHub, the next run
uses it): EV and odds ranges, sports, markets, corners and first halves, books, hours to kick-off,
alerts per run, drop alerts on/off (and their own minimum EV), sport:market pairs to skip and
Pinnacle's minimum limit per sport. Commands sent to the
bot (/settings, /set, /reset: sports_common/bot_settings.py) override it from the next run; the
overrides live in ``--overrides`` (the workflow keeps it on the odds-archive branch).
Every sent alert is followed to kick-off and then appended to ``--archive`` (one CSV a day) with
Pinnacle's closing fair price and its EV at the close, the yardstick (scripts/alerts_report.py).

Pinnacle's boards for soccer, tennis and basketball are the reference; Unibet and Bingoal (Kambi)
are read in full, Napoleon (Superbet) in full only for matched games kicking off within
``--napoleon-hours`` (its details are ~1 MB a match) and by its main market otherwise.

With ``--loop-minutes`` one run scans back to back for that long (at most one scan start per ``--every``
seconds), so an opportunity is seen within about a minute instead of the 3-8 minutes of one scan per
dispatched run; the state is kept in memory between scans and written after each.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import gzip
import json
import logging
import math
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

from sports_common.belgian_board import (KAMBI_SPORTS, MONEYLINE_ONLY, SUPERBET_SPORTS, fetch_altenar_board, fetch_altenar_details, fetch_eurobet_board,
                                         fetch_kambi_board, fetch_superbet_details,
                                         fetch_superbet_list, parse_superbet_event)
import pandas as pd

from sports_common.betting import kelly_fraction
from sports_common.edge_score import predict
from sports_common.edges import (ALERT_COLUMNS, book_prices, fair_prices, find_edges, select_alerts, selection_key, track_closing, track_moves,
                                 track_drops, web_payload)
from sports_common.bot_settings import apply as apply_commands
from sports_common.bot_settings import read_commands
from sports_common import bets
from sports_common.notify import send, send_one
from sports_common.odds_archive import append_rows
from sports_common.matching import match_by_players, match_events, unique_events
from sports_common.settle import KEY as RESULT_KEY
from sports_common.pinnacle import (BASKETBALL, BOXING, CRICKET, DARTS, ESPORTS, FOOTBALL, HANDBALL, HOCKEY, MMA, RUGBY_UNION, SNOOKER, SOCCER,
                                     TENNIS, VOLLEYBALL, fetch_board)
from sports_common.secrets import install_log_redaction
from sports_common.superbet import split_match_name

PINNACLE_SPORTS = {"Soccer": SOCCER, "Tennis": TENNIS, "Basketball": BASKETBALL, "Hockey": HOCKEY,
                   "Volleyball": VOLLEYBALL, "Handball": HANDBALL, "Darts": DARTS, "Snooker": SNOOKER, "E Sports": ESPORTS,
                   "Football": FOOTBALL, "Rugby Union": RUGBY_UNION, "Cricket": CRICKET, "Mixed Martial Arts": MMA, "Boxing": BOXING}
ICONS = {"Soccer": "⚽", "Tennis": "🎾", "Basketball": "🏀", "Hockey": "🏒", "Volleyball": "🏐", "Handball": "🤾",
         "Darts": "🎯", "Snooker": "🎱", "E Sports": "🎮", "Football": "🏈", "Rugby Union": "🏉", "Cricket": "🏏",
         "Mixed Martial Arts": "🥋", "Boxing": "🥊"}
BRUSSELS = ZoneInfo("Europe/Brussels")
SETTINGS = Path(__file__).resolve().parent.parent / "alerts_settings.json"


def superbet_event(e: Dict) -> Dict:
    home, away = split_match_name(e.get("matchName"))
    return {"book": "napoleon", "event_id": e["eventId"], "sport": SUPERBET_SPORTS[e["sportId"]],
            "start": e.get("utcDate"), "home": home, "away": away}


def wanted(edge: Dict, settings: Dict) -> bool:
    """Whether an edge passes the settings' sport, book, market, corners, first-half and odds filters,
    and is not a skipped sport:market (full-match main score only: corners, games, halves stay)."""
    main = not edge.get("units") and edge["period"] == 0
    if main and f"{edge['sport']}:{edge['market']}" in settings.get("skip", []):
        return False
    return (edge["sport"] in settings["sports"] and edge["book"] in settings["books"]
            and edge["market"] in settings["markets"] and settings["min_odds"] <= edge["price"] <= settings["max_odds"]
            and (settings["corners"] or edge.get("units") != "Corners") and (settings["first_half"] or edge["period"] != 1))


def score_edges(edges: List[Dict], drops: Dict, model: Optional[Dict], now: datetime) -> None:
    """Add ``edge`` (the expected closing value, sports_common/edge_score.py; None for a segment the model
    has not proven) to every candidate, and size its stake as quarter-Kelly on that edge instead of the claimed EV."""
    if not model or not edges:
        return
    df = pd.DataFrame(edges)
    df["hrs"] = (pd.to_datetime(df["start"], utc=True) - pd.Timestamp(now)).dt.total_seconds() / 3600
    df["dropped_from"] = [drops.get(selection_key(e)) for e in edges]
    for e, s in zip(edges, predict(model, df)):
        e["edge"] = None if pd.isna(s) else float(s)
        if e["edge"] is not None:
            e["stake"] = kelly_fraction((1 + e["edge"]) / e["price"], e["price"])


def minutes_to_start(edge: Dict, now: datetime) -> float:
    return (datetime.fromisoformat(edge["start"].replace("Z", "+00:00")) - now).total_seconds() / 60


def rank_and_cap(alerts: List[Dict], state: Dict, settings: Dict, now: datetime) -> List[Dict]:
    """The alerts worth most first (stake x expected edge), each stake capped at ``max_stake_pct`` and the first
    ``max_alerts_per_run`` (the ones sent) also at what ``max_match_pct`` leaves after the match's earlier alerts:
    bets on one match win and lose together. ``state["exposure"]`` remembers those until the match starts; a
    repeated alert replaces its own earlier stake. A lowered stake keeps the original in ``full_stake``."""
    cap, match_cap = settings.get("max_stake_pct", 5.0) / 100, settings.get("max_match_pct", 100.0) / 100
    exposure = state["exposure"] = {k: v for k, v in state.get("exposure", {}).items() if minutes_to_start(v, now) > 0}
    for a in alerts:
        a["stake"] = min(a["stake"], cap)
    alerts = sorted(alerts, key=lambda a: a["stake"] * (a["ev"] if a.get("edge") is None else a["edge"]), reverse=True)
    for a in alerts[:settings["max_alerts_per_run"]]:
        match = exposure.setdefault(str(a["event_id"]), {"start": a["start"], "bets": {}})
        key = json.dumps(selection_key(a))
        left = max(0.0, match_cap - sum(v for k, v in match["bets"].items() if k != key))
        if left < a["stake"]:
            a["full_stake"], a["stake"] = a["stake"], left
        match["bets"][key] = a["stake"]
    return alerts


def plan_alerts(edges: List[Dict], drops: Dict, state: Dict, collect: Dict, settings: Dict, now: datetime,
                min_ev: float, model: Optional[Dict] = None) -> Tuple[List[Dict], List[Dict]]:
    """(alerts for the user, every row to track and archive; the first ``max_alerts_per_run`` alerts are sent). Everything the ``collect`` settings allow is
    collected for learning; ``settings`` (the user's) only decide which of those are sent. The two
    streams are de-duplicated separately, so an alert that first showed just under the user's bar
    can still reach them when it grows. With an edge ``model`` the user also needs ``edge >= min_edge_pct``
    (an unproven segment is collected, not sent). Rows carry ``sent`` and ``edge``."""
    score_edges(edges, drops, model, now)
    candidates = select_alerts(edges, drops, state.setdefault("sent", {}), min_ev=collect["min_ev_pct"] / 100, now=now,
                               drop_min_ev=collect.get("drop_min_ev_pct", 0.0) / 100)
    min_edge = settings.get("min_edge_pct", 0.0) / 100
    soonest = settings.get("min_minutes_to_start", 0)  # nobody gets a bet on in less
    mine = [e for e in edges if wanted(e, settings) and e["ev"] < settings["max_ev_pct"] / 100 and minutes_to_start(e, now) >= soonest
            and (model is None or (e.get("edge") is not None and e["edge"] >= min_edge))]
    received = select_alerts(mine, drops if settings["drop_alerts"] else {}, state.setdefault("received", {}), min_ev=min_ev,
                             now=now, drop_min_ev=settings.get("drop_min_ev_pct", 2.0) / 100)
    received = rank_and_cap(received, state, settings, now)
    sent_keys = {selection_key(a) for a in received[:settings["max_alerts_per_run"]]}  # beyond the cap: "…and N more"
    rows = [{**a, "sent": True} for a in received if selection_key(a) in sent_keys]
    rows += [{**a, "sent": False} for a in candidates if selection_key(a) not in sent_keys]
    return received, rows


_MATCH_CACHE: Dict[Tuple[str, object], Tuple[object, bool]] = {}


def scan(napoleon_hours: float, now: datetime, settings: Dict, report: Optional[Dict] = None) -> Tuple[List[Dict], Dict, set, Dict, Dict]:
    """(every matched book price at EV >= 0 within ``settings``, Pinnacle's fair prices, the matched games,
    every matched book price by (selection key, book), each Pinnacle game's current start): ``settings`` is the
    fixed `collect` block. ``report`` (if given) gets ``pinnacle_refused``: the sports Pinnacle refused (403/429)."""
    refused: List[str] = []
    hours = settings["max_hours_to_kickoff"]
    wanted_sports = [sport for sport in settings["sports"]]

    def pinnacle_board() -> List[Dict]:
        rows = []
        for sport, sport_id in PINNACLE_SPORTS.items():
            if sport in wanted_sports:
                try:
                    rows += fetch_board(sport_id)
                except requests.RequestException as e:  # one sport's failure must not cost the others' alerts
                    logging.warning(f"Pinnacle {sport} unavailable this run: {e}")
                    if getattr(getattr(e, "response", None), "status_code", None) in (403, 429):
                        refused.append(sport)
        return rows

    def kambi_board() -> List[Dict]:
        if not {"unibet", "bingoal"} & set(settings["books"]):
            return []
        return [r for sport in KAMBI_SPORTS if sport in wanted_sports for r in fetch_kambi_board(sport, within_hours=hours, now=now)]

    def list_board(book: str, fetch) -> List[Dict]:
        rows = []
        for sport in wanted_sports if book in settings["books"] else []:
            try:
                rows += fetch(sport, within_hours=hours, now=now)
            except (requests.RequestException, ValueError) as e:  # one book's failure must not cost the others' alerts
                logging.warning(f"{book} {sport} unavailable this run: {type(e).__name__}")
        return rows

    def napoleon_list() -> List[Dict]:
        if "napoleon" not in settings["books"]:
            return []
        return [e for e in fetch_superbet_list(within_hours=hours, now=now) if SUPERBET_SPORTS[e["sportId"]] in wanted_sports]

    # one worker per site, each as polite as before (its own calls stay sequential): the sites wait in parallel
    with ThreadPoolExecutor(5) as pool:
        jobs = [pool.submit(pinnacle_board), pool.submit(kambi_board), pool.submit(list_board, "goldenpalace", fetch_altenar_board),
                pool.submit(list_board, "ladbrokes", fetch_eurobet_board), pool.submit(napoleon_list)]
        pinnacle, kambi, golden, ladbrokes, napoleon = (job.result() for job in jobs)
    games = {g["event_id"]: g for g in unique_events(pinnacle, keys=("event_id", "sport", "league", "start", "home", "away"))}
    book_rows = kambi + golden + ladbrokes
    napoleon_events = [superbet_event(e) for e in napoleon if split_match_name(e.get("matchName"))[1]]
    events = unique_events(book_rows) + napoleon_events
    matches = match_events(events, list(games.values()), cache=_MATCH_CACHE)
    # Pinnacle lists some games only through their player props: match Kambi's events by players,
    # give those games the book's team names, then pair Napoleon's events with them by name
    matches.update(match_by_players(book_rows, pinnacle, matches))
    for row in book_rows:
        game = games.get((matches.get((row["book"], row["event_id"])) or (None,))[0])
        if game is not None and not game.get("home"):
            game.update(home=row["home"], away=row["away"])
    unmatched = [e for e in napoleon_events if ("napoleon", e["event_id"]) not in matches]
    matches.update(match_events(unmatched, [g for g in games.values() if g.get("home")], cache=_MATCH_CACHE))

    # Golden Palace soccer kicking off within half the Napoleon window: full markets (corners, Asian lines, halves)
    gp_soon = now + timedelta(hours=napoleon_hours / 2)
    gp = {(r["event_id"], r["sport"]) for r in book_rows if r["book"] == "goldenpalace" and r["sport"] == "Soccer"
          and ("goldenpalace", r["event_id"]) in matches and datetime.fromisoformat(r["start"].replace("Z", "+00:00")) <= gp_soon}
    if gp:
        gp_rows, gp_done = fetch_altenar_details(gp)
        book_rows = [r for r in book_rows if not (r["book"] == "goldenpalace" and r["event_id"] in gp_done)] + gp_rows

    soon = now + timedelta(hours=napoleon_hours)
    detailed = [e for e in napoleon if ("napoleon", e["eventId"]) in matches
                and datetime.fromisoformat(e["utcDate"].replace("Z", "+00:00")) <= soon]
    book_rows += fetch_superbet_details(detailed)
    detailed_ids = {e["eventId"] for e in detailed}
    # games still known only through props (no Kambi event lent them names): detail the unmatched
    # Napoleon events kicking off at the same time and match those by their props' players
    prop_only = [g["start"] for g in games.values() if not g.get("home")]
    when = lambda s: datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    extra = [e for e in napoleon if ("napoleon", e["eventId"]) not in matches and e["eventId"] not in detailed_ids
             and any(abs((when(e["utcDate"]) - when(s)).total_seconds()) <= 1800 for s in prop_only)]
    if extra:
        extra_rows = fetch_superbet_details(extra)
        found = match_by_players(extra_rows, pinnacle, matches)
        matches.update(found)
        book_rows += [r for r in extra_rows if ("napoleon", r["event_id"]) in found]
        detailed_ids |= {e["eventId"] for e in extra}
    for e in napoleon:
        if e["eventId"] not in detailed_ids and ("napoleon", e["eventId"]) in matches:
            book_rows += parse_superbet_event(e, e.get("odds") or [])
    book_rows = [r for r in book_rows if r["sport"] not in MONEYLINE_ONLY or r["market"] == "moneyline"]
    logging.info(f"{len(games)} Pinnacle games, {len(events)} book events, {len(matches)} matched, "
                 f"{len(detailed)} Napoleon details, {len(book_rows)} book prices")
    fair = fair_prices(pinnacle)
    edges = find_edges(book_rows, matches, fair, games, min_ev=0.0, now=now, max_ev=settings["max_ev_pct"] / 100,
                       max_odds=settings["max_odds"], within_hours=hours, min_limit=settings["min_pinnacle_limit"])
    napoleon_of = {game: event_id for (book, event_id), (game, _) in matches.items() if book == "napoleon"}
    for e in edges:  # settlement reads Napoleon's results by this id (names differ between books: "Goyang Orions")
        e["napoleon_id"] = napoleon_of.get(e["event_id"])
    starts = {game_id: game["start"] for game_id, game in games.items()}  # Pinnacle's current start (postponements move it)
    if report is not None:
        report["pinnacle_refused"] = len(refused)
    return ([e for e in edges if wanted(e, settings)], fair, {g for g, _ in matches.values()}, book_prices(book_rows, matches),
            starts)


def period_label(sport: str, period: int) -> Optional[str]:
    """'1st half', 'set 1', 'period 2', 'regular time' or None (the full match)."""
    if period == 6:
        return "regular time"
    if not period:
        return None
    return {"Hockey": f"period {period}", "Tennis": f"set {period}", "Volleyball": f"set {period}",
            "E Sports": f"map {period}"}.get(sport, "1st half" if period == 1 else f"period {period}")


def stake_text(stake: float, bankroll: float) -> str:
    """'stake €8 (1.6%)' with a bankroll set, else 'stake 1.6%'."""
    return f"stake €{stake * bankroll:.0f} ({stake:.1%})" if bankroll else f"stake {stake:.1%}"


KEEP_EDGE = 0.02  # "good down to": the price at which this much expected edge is left


def lowest_price(price: float, edge: Optional[float]) -> Optional[float]:
    """The lowest price still worth taking when the alerted one is gone; None without a proven edge or any room."""
    if edge is None:
        return None
    floor = math.ceil(round(100 * price * (1 + KEEP_EDGE) / (1 + edge), 6)) / 100
    return floor if floor < price else None


def describe(alert: Dict, bankroll: float = 0) -> str:
    """game, pick @ best book (other books), fair price, EV, quarter-Kelly stake, Pinnacle limit and drop."""
    who = {"home": alert["home"], "away": alert["away"]}.get(alert.get("side") or alert["selection"], alert["selection"])
    if alert["market"] == "player_prop":
        pick = f"{alert['side'].title()} {alert['selection']} {alert['line']:g} {alert['units']}"
        alert = {**alert, "units": None}
    elif alert["market"] == "btts":
        pick = f"Both teams to score: {alert['selection'].capitalize()}"
    elif alert["market"] == "moneyline":
        pick = who.capitalize() if who == "draw" else who
    elif alert["market"] == "spread":
        pick = f"{who} {alert['line']:+g}"
    else:
        pick = f"{who + ' ' if alert.get('side') else ''}{alert['selection']} {alert['line']:g}"
    period = period_label(alert["sport"], alert["period"])
    scope = ", ".join(filter(None, [alert.get("units") and alert["units"].lower(), period]))
    kickoff = datetime.fromisoformat(alert["start"].replace("Z", "+00:00")).astimezone(BRUSSELS)
    floor = lowest_price(alert["price"], alert.get("edge"))
    others = ", ".join(f"{b.capitalize()} {p:.2f}" for b, p in sorted(alert["books"].items(), key=lambda bp: -bp[1]) if b != alert["book"])
    lines = [f"{ICONS.get(alert['sport'], '•')} {alert['home']} – {alert['away']} · {kickoff:%a %d/%m %H:%M}",
             f"{pick}{' (' + scope + ')' if scope else ''} @ {alert['price']:.2f} {alert['book'].capitalize()}"
             + (f" · good down to {floor:.2f}" if floor else "") + (f" ({others})" if others else ""),
             f"fair {alert['fair_odds']:.2f} · EV {alert['ev']:+.1%}"
             + (f" · expected edge {alert['edge']:+.1%}" if alert.get("edge") is not None else "")
             + f" · {stake_text(alert['stake'], bankroll)} · Pin limit {alert['limit']}"]
    if alert.get("full_stake"):
        lines.append(f"⚖️ Stake lowered: your earlier alerts on this match already use the match limit. If you skipped them: {stake_text(alert['full_stake'], bankroll)}")
    if alert.get("dropped_from"):
        lines.append(f"📉 Pinnacle fair {1 / alert['dropped_from']:.2f} → {alert['fair_odds']:.2f}")
    if alert.get("league"):
        lines.append(alert["league"])
    if alert.get("url"):
        lines.append(alert["url"])
    return "\n".join(lines)


def load_state(path: Path) -> Dict:
    try:
        with gzip.open(path, "rt") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


class DeliveryFailed(Exception):
    """Telegram did not take a scan's alerts: that scan's state must not be kept, so they are sent again."""


def answer(args: argparse.Namespace, state: Dict, commands: List[str], replies: List[Tuple[int, str]], defaults: Dict,
           overrides: Dict, now: datetime) -> Dict:
    """Carry out the owner's Telegram commands and bet replies; returns the public setting overrides. Bets and
    the bankroll only ever go to ``args.private`` (this repository and its branches are public)."""
    said = []
    if (replies or any(c.lower().startswith("/bets") for c in commands)) and not args.private:
        said.append("⚠️ The private bet log is not available right now: nothing was saved, try again later.")
    elif args.private:
        said += [bets.log_reply(args.private, mid, text, state.get("msgs", {}).get(str(mid)), now.isoformat(timespec="seconds"))
                 for mid, text in replies]
        if any(c.lower().startswith("/bets") for c in commands):
            said.append(bets.summary(args.private, args.archive))
    commands = [c for c in commands if not c.lower().startswith("/bets")]
    if commands:
        private = bets.read_settings(args.private)
        merged, answers = apply_commands(commands, defaults, {**overrides, **private})
        said += answers
        overrides = {k: v for k, v in merged.items() if k not in bets.PRIVATE_SETTINGS}
        args.overrides.parent.mkdir(parents=True, exist_ok=True)
        args.overrides.write_text(json.dumps(overrides, indent=1))
        secret = {k: v for k, v in merged.items() if k in bets.PRIVATE_SETTINGS}
        if args.private:
            bets.write_settings(args.private, secret)
        elif secret:
            said.append("⚠️ The bankroll was not saved: private storage is not available right now.")
    if said:
        send(said)
    return overrides


def deliver(alerts: List[Dict], bankroll: float, state: Dict, now: datetime) -> None:
    """Send each alert as its own message and remember its id for a few days, so a reply can log a bet on it."""
    old = (now - timedelta(days=4)).isoformat(timespec="seconds").replace("+00:00", "Z")
    messages = state["msgs"] = {k: a for k, a in state.get("msgs", {}).items() if a["captured_at"] > old}
    stamp = now.isoformat(timespec="seconds").replace("+00:00", "Z")  # as in edges.track_closing
    for i, alert in enumerate(alerts):
        if i:
            time.sleep(1)  # Telegram allows about one message a second in a chat
        message_id = send_one(describe(alert, bankroll))
        if message_id is None:
            raise DeliveryFailed(f"alert {i + 1} of {len(alerts)}")
        messages[str(message_id)] = {**{k: alert.get(k) for k in bets.ALERT_KEY + ("start", "book", "edge", "price")}, "captured_at": stamp}


def run_once(args: argparse.Namespace, state: Dict, now: datetime, report: Dict) -> None:
    """One scan: the bot's commands, the settings, every book against Pinnacle, the user's alerts, the
    closing-price tracking, the archive and the app's payload. ``state`` is updated in place."""
    file_settings = json.loads(args.settings.read_text())
    collect = file_settings["collect"]  # what is collected for learning: fixed, never changed by the bot
    defaults = {k: v for k, v in file_settings.items() if k != "collect"}  # what the user receives
    overrides = json.loads(args.overrides.read_text()) if args.overrides and args.overrides.exists() else {}
    overrides.pop("collect", None)
    if args.overrides and not args.dry_run:
        try:
            commands, replies, state["tg_offset"] = read_commands(state.get("tg_offset", 0))
        except Exception as e:  # never let the bot's inbox stop the alerts
            logging.warning(f"Telegram commands unavailable: {type(e).__name__}")
            commands, replies = [], []
        overrides = answer(args, state, commands, replies, defaults, overrides, now)
    settings = {**defaults, **overrides, **bets.read_settings(args.private)}
    min_ev = args.min_ev if args.min_ev is not None else settings["min_ev_pct"] / 100
    edges, fair, matched_games, prices, starts = scan(args.napoleon_hours, now, collect, report)
    track_moves(state.setdefault("book", {}), prices, fair, edges, now)
    drops = track_drops(state.setdefault("fair", {}), fair, matched_games, now)
    model = json.loads(args.edge_model.read_text()) if args.edge_model and args.edge_model.exists() else None
    alerts, rows = plan_alerts(edges, drops, state, collect, settings, now, min_ev, model)
    logging.info(f"{len(rows)} candidates collected, {len(alerts)} for you, {len(drops)} Pinnacle drops")
    cap = settings["max_alerts_per_run"]
    if args.dry_run:
        print("\n\n".join(describe(a) for a in alerts[:cap]))
        return
    deliver(alerts[:cap], settings.get("bankroll") or 0, state, now)
    if len(alerts) > cap:
        send([f"…and {len(alerts) - cap} more worth less"])
    closed = track_closing(state.setdefault("open", {}), rows, fair, now, prices, starts)
    if args.archive and closed:
        logging.info(f"{len(closed)} alerts closed, logged to {append_rows(closed, ALERT_COLUMNS, args.archive)}")
    # the payload changes every run (EVs move): rewrite it when alerts open or close, else every 30 min,
    # so the odds-archive branch does not get a commit every 5 minutes
    signature = sorted(state["open"])
    due = now.timestamp() - state.get("web_written_at", 0) >= 30 * 60
    if args.web_out and args.archive and (due or closed or signature != state.get("web_signature")):
        state["web_written_at"], state["web_signature"] = now.timestamp(), signature
        since = (now - timedelta(days=30)).strftime("%Y-%m-%d")
        history = []
        for path in sorted(args.archive.glob("*.csv")):
            if path.stem >= since:
                with open(path, newline="", encoding="utf-8") as fh:
                    history += list(csv.DictReader(fh))
        results = {}  # real outcomes, written hourly by scripts/settle_alerts.py
        for path in sorted((args.archive.parent / "alert_results").glob("*.csv")):
            if path.stem >= since:
                with open(path, newline="", encoding="utf-8") as fh:
                    results.update({tuple(r.get(k) or "" for k in RESULT_KEY): r for r in csv.DictReader(fh)})
        history = [r for r in history if r.get("sent") in (None, "", "True")]  # rows from before `sent` existed were all sent
        for row in history:
            settled = results.get(tuple(row.get(k) or "" for k in RESULT_KEY)) or {}
            row.update(result=settled.get("result"), pnl=float(settled["pnl"]) if settled.get("pnl") else None,
                       score=(f"{settled['score_home']}-{settled['score_away']}" if settled.get("score_away") else settled.get("score_home") or settled["result"])
                       if settled.get("result") else None)
            for k in ("price", "ev", "fair_prob", "stake", "close_prob", "ev_at_close", "line", "limit", "dropped_from"):
                row[k] = float(row[k]) if row.get(k) not in (None, "") else None
            row["period"] = int(float(row.get("period") or 0))
            for k in ("units", "side", "league"):
                row[k] = row.get(k) or None
        args.web_out.parent.mkdir(parents=True, exist_ok=True)
        args.web_out.write_text(json.dumps(web_payload(state["open"], history, now), allow_nan=False))


def save_state(state: Dict, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as raw_f:
            with gzip.GzipFile(fileobj=raw_f, mode="wb") as gz:
                gz.write(json.dumps(state).encode("utf-8"))
            raw_f.flush()
            os.fsync(raw_f.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


MAX_GAP = 300.0  # seconds: the slowest a loop backs off to after Pinnacle refusals


def loop(scan_once: Callable[[Dict, Dict], None], state: Dict, minutes: float, every: float,
         save: Callable[[Dict], None], sleep: Callable[[float], None] = time.sleep,
         clock: Callable[[], float] = time.monotonic) -> int:
    """Run ``scan_once(state, report)`` back to back for ``minutes`` (once when 0), starting at most one scan
    per ``every`` seconds and saving the state after each; returns the number of scans. After a scan Pinnacle
    refused (``report["pinnacle_refused"]``) the gap doubles, up to MAX_GAP, then shrinks back by 20% per clean
    scan. A failed delivery restores the state from before that scan (keeping the bot's inbox offset), saves it
    and raises; in a loop any other failure is logged, its scan undone, and the next scan runs."""
    end = clock() + minutes * 60
    gap, scans = every, 0
    while True:
        started = clock()
        before = json.loads(json.dumps(state))
        report: Dict = {}
        try:
            scan_once(state, report)
        except Exception as e:
            offset = state.get("tg_offset")
            state.clear()
            state.update(before)
            if offset is not None:
                state["tg_offset"] = offset
            if isinstance(e, DeliveryFailed):
                save(state)
                raise
            if minutes <= 0:
                raise
            logging.exception("Scan failed; it is undone and the next one runs")
        else:
            save(state)
        scans += 1
        if minutes <= 0:
            return scans
        gap = min(gap * 2, MAX_GAP) if report.get("pinnacle_refused") else max(every, gap * 0.8)
        wait = max(0.0, gap - (clock() - started))
        if clock() + wait >= end:
            return scans
        if gap > every:
            logging.info(f"Pinnacle refused {report.get('pinnacle_refused', 0)} sports: next scan in {wait:.0f} s")
        sleep(wait)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print alerts instead of sending them")
    parser.add_argument("--min-ev", type=float, help="override the settings' min_ev_pct (0.02 = 2%%)")
    parser.add_argument("--settings", type=Path, default=SETTINGS)
    parser.add_argument("--edge-model", type=Path, help="expected-edge model (scripts/train_edge_score.py); without one the settings alone decide")
    parser.add_argument("--web-out", type=Path, help="write the app's Alerts payload here (JSON)")
    parser.add_argument("--overrides", type=Path, help="settings changed from Telegram (read and written)")
    parser.add_argument("--napoleon-hours", type=float, default=6)
    parser.add_argument("--state", type=Path, default=Path("alerts_state.json.gz"))
    parser.add_argument("--archive", type=Path, help="log closed alerts here (the odds-archive checkout)")
    parser.add_argument("--loop-minutes", type=float, default=0, help="scan back to back for this long (0: one scan)")
    parser.add_argument("--every", type=float, default=60, help="seconds between scan starts in a loop (at least)")
    parser.add_argument("--private", type=Path, help="checkout of the private repository with the owner's bets and bankroll")
    args = parser.parse_args()
    if args.private and not (args.private / "README.md").exists():  # its checkout failed: alerts go on without it
        args.private = None
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    install_log_redaction()
    state = load_state(args.state)
    save = (lambda _: None) if args.dry_run else (lambda st: save_state(st, args.state))
    try:
        scans = loop(lambda st, report: run_once(args, st, datetime.now(timezone.utc), report), state,
                     args.loop_minutes, args.every, save)
    except DeliveryFailed:
        raise SystemExit("Telegram send failed")
    if args.loop_minutes > 0:
        logging.info(f"{scans} scans this run")


if __name__ == "__main__":
    main()
