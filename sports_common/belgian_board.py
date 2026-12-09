"""Every Belgian book's prices for whole sports, keyed like Pinnacle's board (sports_common/pinnacle.py).

A price row is ``book, event_id, sport, league, start, home, away`` plus the market key Pinnacle
uses: ``market`` (moneyline, spread, total, team_total), ``period`` (0 match, 1 first half/set),
``units`` (None for the main score; "Corners", "Games"), ``side`` (team totals), ``line`` and
``selection`` (home/draw/away, over/under). Markets that Pinnacle does not price the same way
(combos, 3-way handicaps, second halves, cards, player props) are dropped, never guessed.

Kambi (Unibet, Bingoal): a sport's list view has every match with its main market; batched
``betoffer/event/{id,id,...}`` calls add the rest. Napoleon (Superbet): ``events/by-date`` has the
main market, ``events/{id}`` everything (about 1 MB a match, so callers pick which matches).
"""
import logging
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

import requests
from urllib.parse import quote

from sports_common.kambi import OPERATORS, kambi_get, outcome_price
from sports_common.matching import player_key
from sports_common.superbet import event_details, events_by_date, split_match_name

logger = logging.getLogger(__name__)

# --- links to a match at each book (formats taken from real match pages, Nov 2026) ---
KAMBI_LINKS = {"unibet": "https://fr.unibetsports.be/betting/sports/event/{id}",
               "bingoal": "https://www.bingoalsport.be/fr/Sports/event/{id}"}
# Napoleon's path names the sport and teams before the id; only "football" was seen on a real link
NAPOLEON_SPORT_SLUGS = {"Soccer": "football", "Tennis": "tennis", "Basketball": "basketball", "Hockey": "ice-hockey",
                        "Volleyball": "volleyball", "Handball": "handball", "Darts": "darts", "Snooker": "snooker",
                        "E Sports": "esports", "Football": "american-football", "Rugby Union": "rugby", "Cricket": "cricket",
                        "Mixed Martial Arts": "mma", "Boxing": "boxing"}


def _slug(text: str) -> str:
    plain = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")


def slip_link(row: Dict) -> Optional[str]:
    """The row's link with its selection already on the bet slip, where the book takes one (tested on Android,
    27 Nov 2026): Unibet's Kambi coupon (| percent-encoded; plain | did not work) and Napoleon's bets[] on the
    match page. Bingoal, Golden Palace and Ladbrokes ignored every format tried: their match page stays."""
    url, oid = row.get("url"), row.get("outcome_id")
    if not url or oid in (None, ""):
        return url
    if row["book"] == "unibet":
        return f"{url}?coupon=" + quote(f"single|{oid}||replace", safe="")
    if row["book"] == "napoleon" and row.get("odd_uuid"):
        return f"{url}&bets[]=" + quote(f"{row['event_id']},{oid},{row.get('sbv') or ''},0,{row['odd_uuid']}", safe="")
    return url


def napoleon_link(event: Dict, sport: str, home: str, away: str) -> str:
    """https://napoleonsports.be/en-be/bet/football/netherlands-vs-greece-15339575?t=offer-prematch-32376&mdt=o
    (the query names the tournament)."""
    return (f"https://napoleonsports.be/en-be/bet/{NAPOLEON_SPORT_SLUGS.get(sport, _slug(sport))}/"
            f"{_slug(home)}-vs-{_slug(away)}-{event['eventId']}?t=offer-prematch-{event.get('tournamentId')}&mdt=o")


def golden_palace_link(sport_id, category_id, champ_id, event_id) -> str:
    return f"https://www.goldenpalacesports.be/fr#/sport/{sport_id}/category/{category_id}/championship/{champ_id}/event/{event_id}"

KAMBI_SPORTS = {"Soccer": "football", "Tennis": "tennis", "Basketball": "basketball",  # Pinnacle name -> Kambi
                "Hockey": "ice_hockey", "Volleyball": "volleyball", "Handball": "handball",
                "Darts": "darts", "Snooker": "snooker", "E Sports": "esports", "Football": "american_football",
                "Rugby Union": "rugby_union", "Cricket": "cricket", "Mixed Martial Arts": "ufc_mma", "Boxing": "boxing"}
SUPERBET_SPORTS = {5: "Soccer", 2: "Tennis", 4: "Basketball", 3: "Hockey", 1: "Volleyball", 11: "Handball",
                   13: "Darts", 6: "Snooker", 54: "E Sports", 55: "E Sports", 80: "E Sports", 12: "Football",
                   8: "Rugby Union", 32: "Cricket", 39: "E Sports", 88: "E Sports", 40: "Mixed Martial Arts", 34: "Boxing"}  # Pinnacle's names ("Football" is American football)
# Sports added Nov 2026 whose handicaps and totals count units we cannot tell apart safely (legs or sets,
# maps or rounds): only their match winner is compared
MONEYLINE_ONLY = {"Darts", "Snooker", "E Sports", "Cricket", "Mixed Martial Arts", "Boxing"}
REGULATION = 6  # Pinnacle's period for ice hockey's regular time (period 0 includes overtime and shootout)
_STAT = r"(goal|point|corner|game|set)s?\b"  # "Game Handicap" and "Total Games" alike
_UNITS = {"corner": "Corners", "game": "Games"}
_KAMBI_SELECTION = {"OT_ONE": "home", "OT_CROSS": "draw", "OT_TWO": "away", "OT_OVER": "over", "OT_UNDER": "under",
                    "OT_YES": "yes", "OT_NO": "no"}
BTTS = {"market": "btts", "period": 0, "units": None, "side": None}  # soccer both teams to score, regular time
_SUPERBET_SELECTION = {"1": "home", "X": "draw", "2": "away"}
# Exact names only: books also list "First to 100 Points" or "Next Corner" as 2-way "Match" offers.
_KAMBI_MONEYLINE = re.compile(r"(full time|half time|match odds|match|moneyline|most corners)"
                              r"( - (including overtime|regular time).*)?$", re.I)
_SUPERBET_MONEYLINE = re.compile(r"(full time|half time|match winner|winner( \(incl\. (overtime and penalties|overtime|super over)\))?"
                                 r"|(match betting|moneyline|to win the match)( \(incl\. overtime\))?)$", re.I)


def _units(label: str) -> Optional[str]:
    match = re.search(_STAT, label, re.I)
    return _UNITS.get(match.group(1).lower()) if match else None


def _period(label: str) -> Optional[int]:
    """0 for the match (overtime included), 1 for the first half, REGULATION for ice hockey's regular
    time; None for anything else (2nd half, single sets, quarters, hockey periods...)."""
    low = label.lower()
    if "2nd half" in low or re.search(r"set \d|quarter|period \d", low):
        return None
    if "regular time" in low:
        return REGULATION
    return 1 if ("1st half" in low or low.startswith("half time")) else 0


def _with_sport(key: Optional[Dict], sport: str, label: str) -> Optional[Dict]:
    """Sport quirks: volleyball points are a side unit (its main score is sets, unlike basketball);
    hockey timing is handled in ``parse_superbet_event``."""
    if key is None:
        return None
    if sport == "Volleyball" and "point" in label.lower():
        key = {**key, "units": "Points"}
    return key


def _side(label: str, home: str, away: str) -> Optional[str]:
    """Whose team total a label is: the team's full name as whole words ("AZ" not inside "Hazard")."""
    for side, name in (("home", home), ("away", away)):
        if name and re.search(rf"(?<!\w){re.escape(name.lower())}(?!\w)", label.lower()):
            return side
    return None


def kambi_market(label: str, offer_type: str, outcome_types: set, home: str, away: str) -> Optional[Dict]:
    """The market key of a Kambi bet offer (without line and selection), or None when it has no
    Pinnacle equivalent."""
    if label.strip().lower() == "both teams to score" and outcome_types == {"OT_YES", "OT_NO"}:
        return dict(BTTS)
    period = _period(label)
    plain = re.sub(r" - including overtime( and penalty shootout)?", "", label, flags=re.I)
    if period is None or re.search(r"card|booking|odd/even|&| and |draw no bet|double chance|player", plain, re.I):
        return None
    if (offer_type == "Match" and _KAMBI_MONEYLINE.match(label)
            and outcome_types in ({"OT_ONE", "OT_CROSS", "OT_TWO"}, {"OT_ONE", "OT_TWO"})):
        return {"market": "moneyline", "period": period, "units": _units(label), "side": None}
    if offer_type in ("Over/Under", "Asian Over/Under") and re.match(r"total " + _STAT, label, re.I):
        side = _side(label, home, away)
        return {"market": "team_total" if side else "total", "period": period, "units": _units(label), "side": side}
    if "Handicap" in offer_type and outcome_types == {"OT_ONE", "OT_TWO"} and re.search(r"handicap|spread|puck line", label, re.I):
        return {"market": "spread", "period": period, "units": _units(label), "side": None}
    return None


def kambi_part(label: str, offer_type: str, outcome_types: set, home: str, away: str, sport: str) -> Optional[Dict]:
    """The key of a one-period / one-set Kambi offer ("Period 1", "Total Goals - Period 2", "Point Handicap
    - Set 1"; period = its number), or None."""
    match = re.match(r"^(.*?)(?: - )?(period|set) (\d)$", label.strip(), re.I)
    if not match or sport not in PART_SPORTS:
        return None
    rest = match.group(1).strip() or "Match"  # "Period 1" alone is that period's winner
    key = _with_sport(kambi_market(rest, offer_type, outcome_types, home, away), sport, rest)
    if key is None or key["period"] != 0:
        return None
    return {**key, "period": int(match.group(3)), **({"units": "Points"} if sport == "Volleyball" else {})}


# Kambi's basketball player over/unders -> Pinnacle's stat names (sports_common.pinnacle.PROP_STATS)
KAMBI_PROPS = {"points scored by the player": "points", "rebounds by the player": "rebounds",
               "assists by the player": "assists", "3-point field goals made by the player": "threes",
               "points, rebounds & assists by the player": "pts+reb+ast"}


def kambi_prop(label: str, offer_type: str) -> Optional[str]:
    """The stat of a Kambi player over/under (overtime included, like Pinnacle's), or None."""
    if offer_type != "Player Occurrence Line":
        return None
    return KAMBI_PROPS.get(re.sub(r" - including overtime$", "", label.strip(), flags=re.I).lower())


def parse_kambi_event(event: Dict, offers: Iterable[Dict], book: str, sport: str) -> List[Dict]:
    """Price rows of one Kambi event from its bet offers."""
    home, away = event.get("homeName") or "", event.get("awayName") or ""
    base = {"book": book, "event_id": event["id"], "sport": sport, "league": event.get("group"),
            "start": event.get("start"), "home": home, "away": away, "url": KAMBI_LINKS.get(book, "").format(id=event["id"]) or None}
    rows = []
    for offer in offers:
        outcomes = offer.get("outcomes") or []
        label = (offer.get("criterion") or {}).get("englishLabel") or (offer.get("criterion") or {}).get("label", "")
        stat = kambi_prop(label, (offer.get("betOfferType") or {}).get("englishName") or (offer.get("betOfferType") or {}).get("name", ""))
        if stat:
            priced = [(o, outcome_price(o)) for o in outcomes if o.get("type") in ("OT_OVER", "OT_UNDER")]
            players = {o.get("participant") for o, _ in priced}
            if len(priced) == 2 and len(players) == 1 and all(p for _, p in priced) and None not in players:
                rows += [{**base, "market": "player_prop", "period": 0, "units": stat, "side": player_key(o["participant"]),
                          "line": o["line"] / 1000 if o.get("line") is not None else None,
                          "selection": _KAMBI_SELECTION[o["type"]], "price": price, "outcome_id": o.get("id"),
                          "url": slip_link({**base, "outcome_id": o.get("id")})} for o, price in priced]
            continue
        offer_type = (offer.get("betOfferType") or {}).get("englishName") or (offer.get("betOfferType") or {}).get("name", "")
        types = {o.get("type") for o in outcomes}
        key = (kambi_part(label, offer_type, types, home, away, sport)
               or _with_sport(kambi_market(label, offer_type, types, home, away), sport, label))
        if key is None:
            continue
        priced = [(o, outcome_price(o)) for o in outcomes]
        if any(price is None for _, price in priced):  # a market counts only with every side open
            continue
        for o, price in priced:
            line = o["line"] / 1000 if o.get("line") is not None else None
            row = {**base, **key, "line": line, "selection": _KAMBI_SELECTION[o["type"]], "price": price, "outcome_id": o.get("id")}
            rows.append({**row, "url": slip_link(row)})
    return rows


def _upcoming(event: Dict, now: datetime, within_hours: float) -> bool:
    if event.get("state") not in (None, "NOT_STARTED") or not event.get("homeName") or not event.get("start"):
        return False
    if "esports" in str(event.get("path")).lower():
        return False
    start = datetime.fromisoformat(event["start"].replace("Z", "+00:00"))
    return now < start <= now + timedelta(hours=within_hours)


def fetch_kambi_board(sport: str, within_hours: float = 36, batch: int = 40, now: Optional[datetime] = None,
                      pause: float = 0.3) -> List[Dict]:
    """All markets of every upcoming match of a sport (Pinnacle's sport name) at Unibet and Bingoal:
    one list call plus one call per ``batch`` matches, per book (fetched in parallel across operators)."""
    from concurrent.futures import ThreadPoolExecutor

    now = now or datetime.now(timezone.utc)

    def one_operator(item: Tuple[str, str]) -> List[Dict]:
        book, operator = item
        rows: List[Dict] = []
        try:
            listed = kambi_get(operator, f"listView/{KAMBI_SPORTS[sport]}/all/all/all/matches.json").get("events") or []
        except (requests.RequestException, ValueError) as e:
            logger.warning(f"[Kambi] {book} {sport} list: {e}")
            return rows
        events = {item["event"]["id"]: item["event"] for item in listed if _upcoming(item.get("event") or {}, now, within_hours)}
        ids = list(events)
        for i in range(0, len(ids), batch):
            chunk = ids[i:i + batch]
            time.sleep(pause)
            try:
                offers = kambi_get(operator, f"betoffer/event/{','.join(map(str, chunk))}.json").get("betOffers") or []
            except (requests.RequestException, ValueError) as e:
                logger.warning(f"[Kambi] {book} {sport} offers: {e}")
                continue
            by_event: Dict[int, List[Dict]] = {}
            for offer in offers:
                by_event.setdefault(offer.get("eventId"), []).append(offer)
            for event_id in chunk:
                rows += parse_kambi_event(events[event_id], by_event.get(event_id, []), book, sport)
        return rows

    with ThreadPoolExecutor(len(OPERATORS)) as pool:
        return [r for op_rows in pool.map(one_operator, OPERATORS.items()) for r in op_rows]


def superbet_market(name: str, home: str, away: str) -> Optional[Dict]:
    """The market key of a Superbet market name (without line and selection), or None."""
    if name.strip().lower() == "both teams to score":
        return dict(BTTS)
    period = _period(name)
    name = re.sub(r"^1st Half - ", "", name)
    if period is None or re.search(r"&| or |card|booking|multigoal|exact|correct|/", name, re.I):
        return None
    if _SUPERBET_MONEYLINE.match(name):
        return {"market": "moneyline", "period": 1 if name.lower().startswith("half time") else period,
                "units": None, "side": None}
    if re.match(r"(asian )?total " + _STAT, name, re.I) and "odd/even" not in name.lower():
        side = _side(name, home, away)
        return {"market": "team_total" if side else "total", "period": period, "units": _units(name), "side": side}
    if re.match(r"(asian )?(handicap|points? handicap|game handicap|set handicap|puck line)", name, re.I):
        return {"market": "spread", "period": period, "units": _units(name), "side": None}
    return None


# Napoleon's player over/unders ("Player - Total Points (incl. overtime)") -> Pinnacle's stat names
SUPERBET_PROPS = {"points": "points", "rebounds": "rebounds", "assists": "assists", "3 pointers made": "threes",
                  "points + rebounds + assists": "pts+reb+ast"}
_SUPERBET_PROP_MARKET = re.compile(r"^player - total (.+?) \(incl\. overtime\)$", re.I)
_SUPERBET_PROP_OUTCOME = re.compile(r"^(.+?), (.+?) - (over|under) ([\d.]+)$", re.I)


def superbet_props(odds: Iterable[Dict], base: Dict) -> List[Dict]:
    """Napoleon player over/unders: "Bonner, DeWanna - Over 8.5" in "Player - Total Points (incl.
    overtime)", kept when both sides of a player's line are open."""
    lines: Dict[Tuple, Dict[str, float]] = {}
    for o in odds:
        market = _SUPERBET_PROP_MARKET.match(o.get("marketName") or "")
        stat = SUPERBET_PROPS.get(market.group(1).lower()) if market else None
        outcome = _SUPERBET_PROP_OUTCOME.match(str(o.get("name") or "")) if stat else None
        if not outcome:
            continue
        last, first, side, line = outcome.groups()
        key = (stat, player_key(f"{first} {last}"), float(line))
        lines.setdefault(key, {})[side.lower()] = (round(float(o["price"]), 3)
                                                    if o.get("status") == "active" and o.get("price") else None)
    return [{**base, "market": "player_prop", "period": 0, "units": stat, "side": player, "line": line,
             "selection": sel, "price": price}
            for (stat, player, line), prices in lines.items() if set(prices) == {"over", "under"} and all(prices.values())
            for sel, price in prices.items()]


# "Set X - Winner", "Period 1 - Total Goals", "Set 1. - Point handicap": one set or period, numbered in the
# odd's specifiers (setnr / periodnr). Pinnacle prices hockey periods 1-3, tennis and volleyball set 1.
_SUPERBET_PART = re.compile(r"^(set|period) (x|\d)\.? ?- ?(.+)$", re.I)
PART_SPORTS = {"Hockey", "Tennis", "Volleyball"}


def superbet_part(odd: Dict, sport: str, home: str, away: str) -> Optional[Dict]:
    """The market key of a one-set / one-period Napoleon market (period = the set or period number), or None."""
    match = _SUPERBET_PART.match(odd.get("marketName") or "")
    spec = odd.get("specifiers") or {}
    number = spec.get("setnr") or spec.get("periodnr")
    if not match or sport not in PART_SPORTS or not str(number or "").isdigit():
        return None
    key = _with_sport(superbet_market(match.group(3), home, away), sport, match.group(3))
    if key is None or key["period"] != 0:
        return None
    key = {**key, "period": int(number)}
    if sport == "Volleyball":  # Pinnacle labels every set-1 market in points, the set winner included
        key["units"] = "Points"
    return key


def parse_superbet_event(event: Dict, odds: Iterable[Dict]) -> List[Dict]:
    """Napoleon price rows of one Superbet event."""
    home, away = split_match_name(event.get("matchName"))
    sport = SUPERBET_SPORTS.get(event.get("sportId"))
    if not home or not away or not sport:
        return []
    base = {"book": "napoleon", "event_id": event["eventId"], "sport": sport, "league": event.get("tournamentId"),
            "start": event.get("utcDate"), "home": home, "away": away, "url": napoleon_link(event, sport, home, away)}
    odds = list(odds)
    markets: Dict[str, List[Dict]] = {}
    unparsed = set()  # e.g. "Draw (-1)": a 3-way handicap, which is not Pinnacle's 2-way spread
    for o in odds:
        part = superbet_part(o, sport, home, away)
        key = part or _with_sport(superbet_market(o.get("marketName") or "", home, away), sport, o.get("marketName") or "")
        if key is None or (part is None and _SUPERBET_PART.match(o.get("marketName") or "")):
            continue
        # Napoleon's ice hockey: "Full Time" (1X2) is regular time; its totals, handicaps and winner say
        # "(incl. overtime and penalties)" and are Pinnacle's period 0. Reading them all as regular time
        # sent 200 fake "under" alerts in Oct-Nov 2026.
        if sport == "Hockey" and key["period"] == 0 and "incl. overtime" not in (o.get("marketName") or "").lower():
            key = {**key, "period": REGULATION}
        market_id = o.get("marketUuid") or o.get("marketId")
        name = str(o.get("name") or "")
        if part:  # "Set 1 - Patrick Schoen", "Period 1 - X": one market per set / period number
            name = re.sub(r"^(set|period) \d+\.? ?- ?", "", name, flags=re.I)
            market_id = f"{market_id}:{key['period']}"
        if key["market"] == "btts":
            selection, line = {"yes": "yes", "no": "no"}.get(name.strip().lower()), None
        elif key["market"] == "moneyline":
            selection, line = _SUPERBET_SELECTION.get(name) or (_side(name, home, away) if part else None), None
        elif key["market"] == "spread":  # "Verl (0.5)": that team's own line
            match = re.match(r"(.+) \(([-+]?[\d.]+)\)$", name)
            selection = _side(match.group(1), home, away) if match else None
            line = float(match.group(2)) if match else None
        else:  # "Over 2.5"
            match = re.match(r"(over|under) ([\d.]+)$", name, re.I)
            selection, line = (match.group(1).lower(), float(match.group(2))) if match else (None, None)
        if selection is None:
            unparsed.add(market_id)
            continue
        price = o.get("price") if o.get("status") == "active" else None
        markets.setdefault(market_id, []).append({**base, **key, "line": line, "selection": selection,
                                                  "price": round(float(price), 3) if price else None,
                                                  # what Superbet's bet-slip links name: outcome code, the odd's uuid, its line
                                                  "outcome_id": o.get("outcomeId"), "odd_uuid": o.get("uuid"),
                                                  "sbv": o.get("specialBetValue") or "",
                                                  "url": slip_link({**base, "outcome_id": o.get("outcomeId"), "odd_uuid": o.get("uuid"),
                                                                    "sbv": o.get("specialBetValue") or ""})})
    rows = []
    for market_id, group in markets.items():
        if market_id in unparsed:
            continue
        by_line: Dict[Optional[float], List[Dict]] = {}
        for row in group:  # one market holds several lines; each counts only with every side open
            by_line.setdefault(abs(row["line"]) if row["line"] is not None else None, []).append(row)
        for line_rows in by_line.values():
            if len(line_rows) >= 2 and all(r["price"] for r in line_rows):
                rows += line_rows
    return rows + (superbet_props(odds, base) if sport == "Basketball" else [])


def fetch_superbet_list(within_hours: float = 36, now: Optional[datetime] = None) -> List[Dict]:
    """Napoleon's upcoming events of our sports (raw Superbet events: main market only)."""
    now = now or datetime.now(timezone.utc)
    start = now.replace(tzinfo=None)
    return [e for e in events_by_date(start, start + timedelta(hours=within_hours)) if e.get("sportId") in SUPERBET_SPORTS]


def fetch_superbet_details(events: Iterable[Dict], pause: float = 0.3, workers: int = 4) -> List[Dict]:
    """Every market of the given Superbet events (one ~1 MB call each, ``workers`` at a time, each
    worker pausing ``pause`` seconds between its calls)."""
    from concurrent.futures import ThreadPoolExecutor

    def one(event: Dict) -> List[Dict]:
        time.sleep(pause)
        try:
            return parse_superbet_event(event, event_details(event["eventId"]).get("odds") or [])
        except (requests.RequestException, ValueError) as e:
            logger.warning(f"[Napoleon] event {event.get('eventId')}: {e}")
            return []

    with ThreadPoolExecutor(workers) as pool:
        return [row for rows in pool.map(one, list(events)) for row in rows]


# --- Golden Palace (Altenar platform) and Ladbrokes Belgium (Eurobet platform): public main-market lists ---
_UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:131.0) Gecko/20100101 Firefox/131.0"}
ALTENAR_URL = "https://sb2frontend-altenar2.biahosted.com/api/widget/GetUpcoming"
ALTENAR_SPORTS = {"Soccer": 66, "Tennis": 68, "Basketball": 67, "Hockey": 70, "Volleyball": 69, "Handball": 73,
                  "Darts": 78, "Snooker": 81, "Football": 75, "Rugby Union": 102, "Cricket": 74, "Mixed Martial Arts": 84, "Boxing": 71}
# market type -> (market, period, units). Left out: 16 "Handicap" (3-way in soccer), draw no bet, double chance.
ALTENAR_MARKETS = {1: ("moneyline", 0, None), 186: ("moneyline", 0, None), 219: ("moneyline", 0, None),
                   340: ("moneyline", 0, None), 406: ("moneyline", 0, None),
                   18: ("total", 0, None), 225: ("total", 0, None), 412: ("total", 0, None),
                   189: ("total", 0, "Games"), 238: ("total", 0, "Points"),
                   223: ("spread", 0, None), 410: ("spread", 0, None), 188: ("spread", 0, None),
                   187: ("spread", 0, "Games"), 237: ("spread", 0, "Points"), 29: ("btts", 0, None)}
_WORD_SELECTION = {"1": "home", "x": "draw", "draw": "draw", "2": "away", "over": "over", "under": "under",
                   "plus": "over", "moins": "under", "yes": "yes", "no": "no"}


def _within(start: str, now: datetime, within_hours: float) -> bool:
    when = datetime.fromisoformat(start.replace("Z", "+00:00"))
    return now < when <= now + timedelta(hours=within_hours)


# Soccer markets read from an event's details (GetEventDetails) besides the list's: Asian handicaps, team
# totals, first half, corners (type -> market, period, units, side)
ALTENAR_DETAIL = {16: ("spread", 0, None), 19: ("team_total", 0, None, "home"), 20: ("team_total", 0, None, "away"),
                  60: ("moneyline", 1, None), 66: ("spread", 1, None), 68: ("total", 1, None),
                  69: ("team_total", 1, None, "home"), 70: ("team_total", 1, None, "away"),
                  165: ("spread", 0, "Corners"), 166: ("total", 0, "Corners"), 167: ("team_total", 0, "Corners", "home"),
                  168: ("team_total", 0, "Corners", "away"), 176: ("spread", 1, "Corners"), 177: ("total", 1, "Corners")}


def _altenar_rows(base: Dict, markets: Iterable[Dict], odds: Dict, sport: str, table: Dict) -> List[Dict]:
    """Rows of one event's Altenar markets. A list market holds ``oddIds``; a detail market a grid
    (``desktopOddIds``: one column per side, one entry per line). Each line counts only with every side
    open, and a line already read from another market of the same kind is skipped."""
    rows, done = [], set()
    for m in markets:
        kind = table.get(m.get("typeId"))
        if kind is None:
            continue
        market, period, units, side = (kind + (None,))[:4]
        if sport == "Hockey" and m["typeId"] == 1:  # hockey's 1x2 is regular time
            period = REGULATION
        ids = m.get("oddIds") or [i for column in m.get("desktopOddIds") or [] for i in column]
        lines: Dict[Optional[float], List] = {}
        for odd_id in ids:
            o = odds.get(odd_id) or {}
            word, _, rest = str(o.get("name") or "").partition(" ")
            selection = _WORD_SELECTION.get(word.lower())
            try:
                line = float(rest.strip("() ")) if market in ("spread", "total", "team_total") else None
            except ValueError:
                line, selection = None, None
            group = lines.setdefault(abs(line) if line is not None else None, [])
            group.append(None if selection is None or o.get("oddStatus") != 0 or not o.get("price") else
                         {**base, "market": market, "period": period, "units": units, "side": side,
                          "line": line, "selection": selection, "price": round(float(o["price"]), 3), "outcome_id": o.get("id")})
        for size, group in lines.items():
            key = (market, period, units, side, size)
            if key in done or len(group) < 2 or None in group or len({r["selection"] for r in group}) != len(group):
                continue
            done.add(key)
            rows += group
    return rows


def parse_altenar(payload: Dict, sport: str, book: str = "goldenpalace") -> List[Dict]:
    """Price rows of an Altenar GetUpcoming payload (main markets of each event), or of one event's
    GetEventDetails payload (soccer: ALTENAR_DETAIL too). "1 (-5.5)" is the home team's line."""
    odds = {o["id"]: o for o in payload.get("odds") or []}
    names = {c["id"]: c["name"] for c in payload.get("competitors") or []}
    if "events" not in payload:  # one event's details
        teams = [c["name"] for c in payload.get("competitors") or []]
        if len(teams) != 2:
            return []
        base = {"book": book, "event_id": payload["id"], "sport": sport, "league": (payload.get("champ") or {}).get("name"),
                "start": payload["startDate"], "home": teams[0], "away": teams[1],
                "url": golden_palace_link((payload.get("sport") or {}).get("id"), (payload.get("category") or {}).get("id"),
                                          (payload.get("champ") or {}).get("id"), payload["id"])}
        unique = {m["id"]: m for m in payload.get("markets") or []}.values()  # a market can sit in several groups
        return _altenar_rows(base, unique, odds, sport, {**ALTENAR_MARKETS, **(ALTENAR_DETAIL if sport == "Soccer" else {})})
    markets = {m["id"]: m for m in payload.get("markets") or []}
    champs = {c["id"]: c["name"] for c in payload.get("champs") or []}
    rows = []
    for event in payload.get("events") or []:
        teams = [names.get(c) for c in event.get("competitorIds") or []]
        if len(teams) != 2 or not all(teams):
            continue
        base = {"book": book, "event_id": event["id"], "sport": sport, "league": champs.get(event.get("champId")),
                "start": event["startDate"], "home": teams[0], "away": teams[1],
                "url": golden_palace_link(event.get("sportId"), event.get("catId"), event.get("champId"), event["id"])}
        rows += _altenar_rows(base, [markets[i] for i in event.get("marketIds") or [] if i in markets], odds, sport, ALTENAR_MARKETS)
    return rows


_ALTENAR_PARAMS = {"culture": "en-GB", "timezoneOffset": 0, "integration": "goldenpalace", "deviceType": 1,
                   "numFormat": "en-GB", "countryCode": "BE"}


_ALTENAR_SESSION = requests.Session()
_ALTENAR_SESSION.headers.update(_UA)


def fetch_altenar_board(sport: str, within_hours: float = 36, now: Optional[datetime] = None) -> List[Dict]:
    """Golden Palace's upcoming main markets of a sport (Pinnacle's sport name); one call."""
    if sport not in ALTENAR_SPORTS:
        return []
    now = now or datetime.now(timezone.utc)
    resp = _ALTENAR_SESSION.get(ALTENAR_URL, timeout=30,
                                params={**_ALTENAR_PARAMS, "eventCount": 0, "sportId": ALTENAR_SPORTS[sport]})
    resp.raise_for_status()
    return [r for r in parse_altenar(resp.json(), sport) if _within(r["start"], now, within_hours)]


def fetch_altenar_details(events: Iterable[Tuple[int, str]], workers: int = 4) -> Tuple[List[Dict], set]:
    """(rows, ids read) of Golden Palace events' full markets: ``events`` are (event id, sport); ~50 KB each
    compressed, four at a time. An event whose call fails keeps its list rows (it is not in the ids)."""
    from concurrent.futures import ThreadPoolExecutor

    def one(item):
        event_id, sport = item
        try:
            resp = _ALTENAR_SESSION.get(ALTENAR_URL.replace("GetUpcoming", "GetEventDetails"), timeout=30,
                                        params={**_ALTENAR_PARAMS, "eventId": event_id})
            resp.raise_for_status()
            return event_id, parse_altenar(resp.json(), sport)
        except (requests.RequestException, ValueError, KeyError) as e:
            logger.warning(f"[Golden Palace] event {event_id}: {type(e).__name__}")
            return event_id, None

    rows, done = [], set()
    with ThreadPoolExecutor(workers) as pool:
        for event_id, got in pool.map(one, list(events)):
            if got is not None:
                rows += got
                done.add(event_id)
    return rows, done


EUROBET_URL = "https://www.ladbrokes.be/detail-service/sport-schedule/services/discipline/{}"
EUROBET_HEADERS = {**_UA, "Accept": "application/json", "X-EB-MarketId": "5", "X-EB-Accept-Language": "fr_BE", "X-EB-PlatformId": "1"}
EUROBET_SPORTS = {"Soccer": "calcio", "Tennis": "tennis", "Basketball": "basket", "Hockey": "hockey-ghiaccio",
                  "Volleyball": "volley", "Handball": "pallamano", "Darts": "freccette", "Snooker": "snooker",
                  "Football": "football-americano", "Cricket": "cricket",
                  "Boxing": "pugilato", "Mixed Martial Arts": "pugilato"}  # one combat list: read for both, matching sorts it
# 2-way winners (overtime included) and soccer/handball's 1X2. Not "1X2" alone: in American football it is a
# 3-way regular-time market listed beside the 2-way "FACE À FACE", and the two would mix under one key.
_EUROBET_MONEYLINE = re.compile(r"(résultat final( 1x2)?|vainqueur( \(abandon exclu\))?|moneyline|face à face|cotes du match)$", re.I)
_EUROBET_TOTAL = re.compile(r"plus/moins de (buts |\(prol\. (et tab )?incl\.\) )?([\d.]+)$", re.I)


def parse_eurobet(payload: Dict, sport: str, book: str = "ladbrokes") -> List[Dict]:
    """Price rows of a Ladbrokes (Eurobet) discipline list: winners and totals whose line is in the
    market name ("PLUS/MOINS DE BUTS 2.5"); prices come in hundredths."""
    rows = []
    for day in (payload.get("result") or {}).get("dataGroupList") or []:
        for item in day.get("itemList") or []:
            info = item.get("eventInfo") or {}
            teams = str(info.get("eventDescription") or "").split(" - ")
            if len(teams) != 2 or not info.get("eventData"):
                continue
            start = datetime.fromtimestamp(info["eventData"] / 1000, timezone.utc).isoformat().replace("+00:00", "Z")
            # the sport is part of the id: the combat list is read once as boxing and once as MMA
            base = {"book": book, "event_id": f"{info.get('programCode')}-{info.get('eventCode')}-{sport}", "sport": sport,
                    "league": info.get("meetingDescription"), "start": start, "home": teams[0].strip(), "away": teams[1].strip(),
                    "url": ("https://www.ladbrokes.be/fr/sports/#!" + item["breadCrumbInfo"]["fullUrl"])
                    if (item.get("breadCrumbInfo") or {}).get("fullUrl") else None}
            for bet in item.get("betGroupList") or []:
                for og in bet.get("oddGroupList") or []:
                    label = str(og.get("oddGroupDescription") or "").strip()
                    total = _EUROBET_TOTAL.match(label)
                    if label.lower() == "les deux équipes marquent":
                        market, line = "btts", None
                    elif _EUROBET_MONEYLINE.match(label):
                        market, line = "moneyline", None
                    elif total and "180" not in label:
                        market, line = "total", float(total.group(3))
                    else:
                        continue
                    period = REGULATION if sport == "Hockey" and label.lower().startswith("résultat final") else 0
                    group = []
                    for o in og.get("oddList") or []:
                        selection = _WORD_SELECTION.get(str(o.get("oddDescription") or "").strip().split(" ")[0].lower())
                        if selection is None or not o.get("oddValue") or (market == "total") != (selection in ("over", "under")):
                            group = []
                            break
                        group.append({**base, "market": market, "period": period, "units": None, "side": None,
                                      "line": line, "selection": selection, "price": round(o["oddValue"] / 100, 3),
                                      "outcome_id": o.get("oddId")})
                    if len(group) >= 2:
                        rows += group
    return rows


_EUROBET_SESSION = requests.Session()
_EUROBET_SESSION.headers.update(EUROBET_HEADERS)


def fetch_eurobet_board(sport: str, within_hours: float = 36, now: Optional[datetime] = None) -> List[Dict]:
    """Ladbrokes Belgium's upcoming main markets of a sport (Pinnacle's sport name); one call."""
    if sport not in EUROBET_SPORTS:
        return []
    now = now or datetime.now(timezone.utc)
    resp = _EUROBET_SESSION.get(EUROBET_URL.format(EUROBET_SPORTS[sport]), timeout=30,
                                params={"prematch": 1, "live": 0})
    resp.raise_for_status()
    return [r for r in parse_eurobet(resp.json(), sport) if _within(r["start"], now, within_hours)]
