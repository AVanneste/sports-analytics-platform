"""Alert settings changed from Telegram: commands to the bot, applied on the next alerts run.

    /settings                 show the current settings
    /set min_ev_pct 3         change one (numbers, on/off, or a list: /set sports Soccer Tennis)
    /reset                    back to alerts_settings.json

Only messages from TELEGRAM_CHAT_ID count. Overrides are kept in a JSON file (the workflow keeps
it on the odds-archive branch) on top of alerts_settings.json, and the update offset in the state.
"""
import json
from typing import Dict, List, Tuple

import requests

from sports_common.secrets import get_secret

CHOICES = {"sports": ["Soccer", "Tennis", "Basketball", "Hockey", "Volleyball", "Handball",
                      "Darts", "Snooker", "E Sports", "Football", "Rugby Union", "Cricket", "Mixed Martial Arts", "Boxing"], "books": ["napoleon", "unibet", "bingoal", "goldenpalace", "ladbrokes"],
           "markets": ["moneyline", "spread", "total", "team_total", "player_prop", "btts"]}
CHOICES["skip"] = [f"{s}:{m}" for s in CHOICES["sports"] for m in CHOICES["markets"]]
HELP = ("Commands: /settings · /set <name> <value> (e.g. /set min_ev_pct 3, /set corners off, "
        "/set sports Soccer Tennis, /set skip Soccer:moneyline Basketball:spread, /set skip none, "
        "/set min_pinnacle_limit Soccer 500) · /reset · /bets shows your real profit. "
        "Log a bet by replying to its alert with your stake (10, or 10 1.95 for another price)")


def read_commands(offset: int) -> Tuple[List[str], List[Tuple[int, str]], int]:
    """Since ``offset``: the texts sent by the owner's chat, the replies to a message as (its id, text)
    (sports_common/bets.py), and the next offset."""
    token, chat = get_secret("TELEGRAM_BOT_TOKEN"), get_secret("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return [], [], offset
    try:
        r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", params={"offset": offset, "timeout": 0}, timeout=20)
        r.raise_for_status()
        updates = r.json().get("result", [])
    except requests.RequestException as e:
        raise RuntimeError(f"Telegram getUpdates failed: {type(e).__name__}") from None
    texts, replies = [], []
    for update in updates:
        offset = max(offset, update["update_id"] + 1)
        message = update.get("message") or {}
        if str((message.get("chat") or {}).get("id")) == str(chat) and message.get("text"):
            text, original = message["text"].strip(), message.get("reply_to_message")
            if original and not text.startswith("/"):
                replies.append((original["message_id"], text))
            else:
                texts.append(text)
    return texts, replies, offset


def _value(name: str, default, words: List[str]):
    """Parse ``words`` into the type of the setting's default value."""
    if isinstance(default, bool):
        if words[0].lower() not in ("on", "off", "true", "false", "yes", "no"):
            raise ValueError("use on or off")
        return words[0].lower() in ("on", "true", "yes")
    if isinstance(default, (int, float)):
        return type(default)(float(words[0]))
    if isinstance(default, list):
        if [x.lower() for x in words] == ["none"]:
            return []
        squash = lambda v: v.lower().replace(" ", "")  # "/set sports Tennis ESports RugbyUnion" (words split on spaces)
        lookup = {squash(v): v for v in CHOICES.get(name, default)}
        unknown = [w for w in words if squash(w) not in lookup]
        if unknown:
            raise ValueError(f"unknown {', '.join(unknown)}; choose from {', '.join(k for k in lookup)}")
        return [lookup[squash(w)] for w in words]
    if isinstance(default, dict):  # one entry: "/set min_pinnacle_limit Soccer 500"
        key = next((k for k in default if k.lower().replace(" ", "") == words[0].lower()), words[0])
        return {**default, key: float(words[1])}
    raise ValueError("unsupported setting")


def apply(commands: List[str], defaults: Dict, overrides: Dict) -> Tuple[Dict, List[str]]:
    """New overrides after ``commands``, and the bot's replies."""
    overrides, replies = dict(overrides), []
    for text in commands:
        words = text.split()
        if not words or not words[0].startswith("/"):
            continue  # plain chat, not a command
        command = words[0].split("@")[0].lower()
        if command in ("/start", "/help"):
            replies.append(f"🤖 I send +EV and dropping-odds alerts. {HELP}")
        elif command == "/settings":
            replies.append("⚙️ What you receive (collection for learning is fixed)\n" + "\n".join(f"{k}: {json.dumps({**defaults, **overrides}[k])}"
                                                     + (" (changed)" if k in overrides else "") for k in defaults))
        elif command == "/reset":
            overrides = {}
            replies.append("⚙️ Back to the defaults (alerts_settings.json).")
        elif command == "/set" and len(words) >= 3 and words[1] in defaults:
            try:
                current = {**defaults, **overrides}[words[1]]
                overrides[words[1]] = _value(words[1], current, words[2:])
                replies.append(f"⚙️ {words[1]} = {json.dumps(overrides[words[1]])} (from the next run)")
            except (ValueError, KeyError, IndexError) as e:
                replies.append(f"⚠️ Could not set {words[1]}: {e}. {HELP}")
        else:
            replies.append(f"⚠️ Unknown command. {HELP}\nSettings: {', '.join(defaults)}")
    return overrides, replies
