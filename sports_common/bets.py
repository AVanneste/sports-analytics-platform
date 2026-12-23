"""The owner's real bets, logged by replying to an alert in Telegram.

    10            staked 10 at the alert's price
    10 1.95       staked 10 at 1.95
    10/2 1.95     asked for 10, the book accepted 2
    won, lost, push, void     set the result by hand (player props are not settled automatically)
    cancel        remove the bet

Stakes and the bankroll are private: they live in ``bets.csv`` and ``settings.json`` of a private repository's
checkout (``--private``), never in this public one, its odds-archive branch, the app's payload or the run logs.
Results and closing prices come from the public alert archive, joined when ``summary`` is asked for.
"""
import csv
import json
import re
from pathlib import Path
from typing import Dict, List, Optional

ALERT_KEY = ("captured_at", "sport", "home", "away", "market", "period", "units", "side", "line", "selection")  # not `start`: it moves
COLUMNS = ("message_id", "logged_at") + ALERT_KEY + ("start", "book", "alert_price", "edge", "price", "asked", "stake", "result")
PRIVATE_SETTINGS = ("bankroll",)
_NUMBER = r"€?\s*(\d+(?:[.,]\d+)?)\s*€?"
_BET = re.compile(rf"{_NUMBER}(?:\s*/\s*{_NUMBER})?(?:(?:\s*@\s*|\s+){_NUMBER})?")
_RESULTS = {"won": "win", "win": "win", "lost": "loss", "loss": "loss", "push": "push", "void": "push"}


def parse_reply(text: str) -> Optional[Dict]:
    """{stake, asked, price} (price None: the alert's), {result} or {cancel}; None when it is none of these."""
    text = text.strip().lower()
    if text in ("cancel", "delete", "x"):
        return {"cancel": True}
    if text in _RESULTS:
        return {"result": _RESULTS[text]}
    found = _BET.fullmatch(text)
    if not found:
        return None
    first, second, price = (float(g.replace(",", ".")) if g else None for g in found.groups())
    stake = first if second is None else second
    if stake <= 0 or stake > first or (price is not None and price <= 1):
        return None
    return {"stake": stake, "asked": first, "price": price}


def read(folder: Path) -> Dict[str, Dict]:
    path = folder / "bets.csv"
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8") as fh:
        return {row["message_id"]: row for row in csv.DictReader(fh)}


def _write(folder: Path, bets: Dict[str, Dict]) -> None:
    tmp = folder / "bets.csv.tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(bets.values())
    tmp.replace(folder / "bets.csv")


def log_reply(folder: Path, message_id: int, text: str, alert: Optional[Dict], now: str) -> str:
    """Apply a reply to the alert message ``message_id`` (``alert`` as remembered when sent); returns the bot's answer."""
    parsed, bets, key = parse_reply(text), read(folder), str(message_id)
    if parsed is None:
        return "⚠️ Not understood. Reply with your stake (10), stake and price (10 1.95), asked/accepted (10/2 1.95), won, lost, void or cancel."
    bet = bets.get(key)
    if "stake" not in parsed and bet is None:
        return "⚠️ No bet logged on that alert."
    if parsed.get("cancel"):
        del bets[key]
        _write(folder, bets)
        return "🗑️ Bet removed."
    if bet is None:
        if alert is None:
            return "⚠️ That alert is too old to log a bet on."
        bet = {**{k: alert.get(k) for k in ALERT_KEY + ("start", "book", "edge")}, "alert_price": alert["price"], "message_id": key, "logged_at": now}
    if "stake" in parsed:
        bet.update(stake=parsed["stake"], asked=parsed["asked"], price=parsed["price"] or bet.get("price") or bet["alert_price"])
    else:
        bet["result"] = parsed["result"]
    bets[key] = bet
    _write(folder, bets)
    cut = f" (asked €{float(bet['asked']):g})" if float(bet["asked"]) > float(bet["stake"]) else ""
    return f"📒 €{float(bet['stake']):g}{cut} @ {float(bet['price']):.2f} {str(bet['book']).capitalize()}: {bet['home']} – {bet['away']}" + (
        f", {bet['result']}" if bet.get("result") else "")


def _key(row: Dict) -> tuple:
    text = lambda v: "" if v is None else re.sub(r"\.0$", "", str(v))
    return tuple(text(row.get(k)) for k in ALERT_KEY)


def _pnl(result: str, stake: float, price: float) -> float:
    return stake * {"win": price - 1, "half_win": (price - 1) / 2, "push": 0.0, "half_loss": -0.5, "loss": -1.0}[result]


def summary(folder: Path, archive: Path) -> str:
    """Real profit on the logged bets, and their prices against Pinnacle's close. ``archive`` is snapshots/alerts."""
    bets = list(read(folder).values())
    if not bets:
        return "📒 No bets logged yet. Reply to an alert with your stake, e.g. 10 or 10 1.95."
    first = min(b["captured_at"] for b in bets)[:10]
    wanted, found = {_key(b) for b in bets}, ({}, {})
    for folder_, into in ((archive, found[0]), (archive.parent / "alert_results", found[1])):
        for path in sorted(folder_.glob("*.csv")):
            if path.stem >= first:
                with open(path, newline="", encoding="utf-8") as fh:
                    into.update({k: row for row in csv.DictReader(fh) if (k := _key(row)) in wanted})
    closes, results = found
    books: Dict[str, List[float]] = {}  # book: bets, asked, staked, settled stake, profit
    clv = []
    for b in bets:
        stake, price, k = float(b["stake"]), float(b["price"]), _key(b)
        result = b["result"] or (results.get(k) or {}).get("result")
        line = books.setdefault(b["book"], [0, 0.0, 0.0, 0.0, 0.0])
        line[0] += 1
        line[1] += float(b["asked"])
        line[2] += stake
        if result:
            line[3] += stake
            line[4] += _pnl(result, stake, price)
        close = (closes.get(k) or {}).get("close_prob")
        if close:
            clv.append(price * float(close) - 1)
    n, asked, staked, settled, profit = (sum(v) for v in zip(*books.values()))
    lines = [f"📒 {n} bets, €{staked:.0f} staked" + (f" of €{asked:.0f} asked" if asked > staked else ""),
             f"Settled €{settled:.0f}: profit €{profit:+.2f}" + (f" (ROI {profit / settled:+.1%})" if settled else "")]
    if clv:
        lines.append(f"Your prices against Pinnacle's close: {sum(clv) / len(clv):+.1%} on {len(clv)} bets")
    for book, (n, asked, staked, settled, profit) in sorted(books.items(), key=lambda kv: -kv[1][2]):
        lines.append(f"{book.capitalize()}: {n} bets, €{profit:+.2f}" + (f", accepted {staked / asked:.0%} of what you asked" if asked > staked else ""))
    return "\n".join(lines)


def read_settings(folder: Optional[Path]) -> Dict:
    path = folder / "settings.json" if folder else None
    return json.loads(path.read_text()) if path and path.exists() else {}


def write_settings(folder: Path, settings: Dict) -> None:
    (folder / "settings.json").write_text(json.dumps(settings, indent=1))
