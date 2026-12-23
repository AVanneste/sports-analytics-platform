"""The private bet log: Telegram replies, settlement at the owner's own price, and nothing private in public files."""
import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from sports_common import bets

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import odds_alerts  # noqa: E402

ALERT = {"captured_at": "2026-12-24T10:00:00Z", "sport": "Soccer", "home": "Genk", "away": "Gent", "market": "total", "period": 0,
         "units": None, "side": None, "line": 2.5, "selection": "over", "start": "2026-12-24T19:00:00Z", "book": "unibet", "edge": 0.05, "price": 2.0}
NOW = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("text,expected", [
    ("10", {"stake": 10, "asked": 10, "price": None}), ("€7,5", {"stake": 7.5, "asked": 7.5, "price": None}),
    ("10 1.95", {"stake": 10, "asked": 10, "price": 1.95}), ("10 @ 1,95", {"stake": 10, "asked": 10, "price": 1.95}),
    ("10/2 1.95", {"stake": 2, "asked": 10, "price": 1.95}), ("10/2", {"stake": 2, "asked": 10, "price": None}),
    ("Won", {"result": "win"}), ("void", {"result": "push"}), ("cancel", {"cancel": True}),
    ("nice one", None), ("0", None), ("2/10", None), ("10 0.95", None), ("101.95", {"stake": 101.95, "asked": 101.95, "price": None})])
def test_replies_are_read_as_stakes_prices_and_results(text, expected):
    assert bets.parse_reply(text) == expected


def _archive(tmp_path, result, start="2026-12-24T19:30:00Z"):
    archive = tmp_path / "snapshots" / "alerts"
    for folder, extra in ((archive, {"close_prob": 0.55}), (archive.parent / "alert_results", {"result": result})):
        folder.mkdir(parents=True, exist_ok=True)
        row = {**ALERT, "start": start, "period": "0.0", **extra}  # postponed since, and written by pandas
        with open(folder / "2026-12-24.csv", "w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(row))
            writer.writeheader()
            writer.writerow(row)
    return archive


def test_a_bet_settles_at_the_price_and_stake_really_obtained(tmp_path):
    assert "No bets" in bets.summary(tmp_path, tmp_path)
    assert "€2 (asked €10) @ 1.90 Unibet" in bets.log_reply(tmp_path, 7, "10/2 1.90", ALERT, "now")
    text = bets.summary(tmp_path, _archive(tmp_path, "win"))
    assert "€2 staked of €10 asked" in text and "profit €+1.80 (ROI +90.0%)" in text
    assert "+4.5% on 1 bets" in text and "accepted 20%" in text  # 1.90 x 0.55 - 1
    assert "profit €+0.90" in bets.summary(tmp_path, _archive(tmp_path, "half_win"))
    bets.log_reply(tmp_path, 7, "lost", None, "now")  # a result by hand wins over the archive's
    assert "€-2.00" in bets.summary(tmp_path, _archive(tmp_path, "win"))
    assert bets.log_reply(tmp_path, 7, "cancel", None, "now").startswith("🗑️") and bets.read(tmp_path) == {}
    assert "too old" in bets.log_reply(tmp_path, 8, "10", None, "now") and "No bet" in bets.log_reply(tmp_path, 8, "won", ALERT, "now")


def _args(tmp_path, private=True):
    folder = tmp_path / "private"
    folder.mkdir(exist_ok=True)
    return argparse.Namespace(private=folder if private else None, archive=tmp_path / "snapshots" / "alerts", overrides=tmp_path / "public" / "o.json")


def test_bankroll_and_bets_never_reach_the_public_files(tmp_path, monkeypatch):
    said = []
    monkeypatch.setattr(odds_alerts, "send", lambda lines: said.extend(lines) or True)
    args = _args(tmp_path)
    state = {"msgs": {"7": ALERT}}
    public = odds_alerts.answer(args, state, ["/set bankroll 1234", "/set min_ev_pct 5", "/bets"], [(7, "17")],
                                {"bankroll": 0, "min_ev_pct": 4.0}, {}, NOW)
    assert public == {"min_ev_pct": 5.0} == json.loads(args.overrides.read_text())
    assert bets.read_settings(args.private) == {"bankroll": 1234} and bets.read(args.private)["7"]["stake"] == "17.0"
    assert len(said) == 4 and "1 bets" in said[1]
    said.clear()
    public = odds_alerts.answer(_args(tmp_path, private=False), state, ["/set bankroll 99"], [(7, "17")], {"bankroll": 0}, public, NOW)
    assert "bankroll" not in public and "nothing was saved" in said[0] and "not saved" in said[-1]


def test_each_alert_is_its_own_message_that_a_reply_can_name(monkeypatch):
    ids, sent = iter([11, 12, None]), []
    monkeypatch.setattr(odds_alerts.time, "sleep", lambda s: None)
    monkeypatch.setattr(odds_alerts, "describe", lambda alert, bankroll: "text")
    monkeypatch.setattr(odds_alerts, "send_one", lambda text: sent.append(text) or next(ids))
    state = {"msgs": {"1": {"captured_at": "2026-12-19T00:00:00Z"}}}
    odds_alerts.deliver([ALERT, {**ALERT, "home": "Anderlecht"}], 0, state, NOW)
    assert list(state["msgs"]) == ["11", "12"] and state["msgs"]["12"]["home"] == "Anderlecht" and len(sent) == 2
    assert state["msgs"]["11"]["captured_at"] == "2026-12-24T10:00:00Z"  # the archive row's stamp
    with pytest.raises(odds_alerts.DeliveryFailed):
        odds_alerts.deliver([ALERT], 0, state, NOW)


def test_lowest_price_keeps_two_percent_edge():
    assert odds_alerts.lowest_price(2.0, 0.05) == 1.95  # 2.00 x 1.02 / 1.05 = 1.943, rounded up
    assert odds_alerts.lowest_price(2.0, 0.02) is None and odds_alerts.lowest_price(2.0, None) is None


def test_replies_and_commands_are_told_apart(monkeypatch):
    from sports_common import bot_settings
    monkeypatch.setattr(bot_settings, "get_secret", lambda name: "5")
    chat = {"chat": {"id": 5}}
    updates = [{"update_id": 1, "message": {**chat, "text": "10 1.95", "reply_to_message": {"message_id": 7}}},
               {"update_id": 2, "message": {**chat, "text": "/bets", "reply_to_message": {"message_id": 7}}},
               {"update_id": 3, "message": {"chat": {"id": 6}, "text": "99", "reply_to_message": {"message_id": 7}}}]
    response = type("R", (), {"raise_for_status": lambda self: None, "json": lambda self: {"result": updates}})()
    monkeypatch.setattr(bot_settings.requests, "get", lambda *a, **k: response)
    assert bot_settings.read_commands(0) == (["/bets"], [(7, "10 1.95")], 4)


def test_the_score_trial_compares_equal_numbers_and_waits_for_enough_alerts():
    import pandas as pd
    from sports_common.edge_trial import compare
    df = pd.DataFrame({"edge": [0.05] * 200 + [0.01] * 200, "trees": [0.0] * 200 + [0.1] * 200,
                       "ev_at_close": [0.02] * 200 + [0.04] * 200, "pnl": [0.0] * 400})
    text = compare(df, 0.045)
    assert "200 alerts each (0% the same)" in text and "Live score: closing value +2.0%" in text and "New score: closing value +4.0%" in text
    assert "too few" in compare(df.head(100), 0.045)


def _bet(event, line, stake, edge, start="2026-12-24T19:00:00Z"):
    return {**ALERT, "event_id": event, "line": line, "stake": stake, "edge": edge, "ev": 0.06, "start": start}


def test_alerts_are_ranked_by_value_and_capped_per_bet_and_match():
    settings = {"max_stake_pct": 2.0, "max_match_pct": 4.0, "max_alerts_per_run": 15}
    state = {"exposure": {"9": {"start": "2026-12-24T09:00:00Z", "bets": {"x": 0.02}}}}
    first = odds_alerts.rank_and_cap([_bet(1, 1.5, 0.010, 0.05), _bet(1, 2.5, 0.045, 0.08), _bet(1, 3.5, 0.018, 0.06)], state, settings, NOW)
    assert [(a["line"], round(a["stake"], 4)) for a in first] == [(2.5, 0.02), (3.5, 0.018), (1.5, 0.002)]  # 4% in all
    assert first[2]["full_stake"] == 0.010 and "full_stake" not in first[0] and list(state["exposure"]) == ["1"]
    state = json.loads(json.dumps(state))  # the state goes through JSON between runs
    again, other, new = (odds_alerts.rank_and_cap([b], state, settings, NOW)[0] for b in (_bet(1, 2.5, 0.05, 0.09), _bet(2, 2.5, 0.01, 0.05), _bet(1, 4.5, 0.01, 0.05)))
    assert again["stake"] == 0.02 and other["stake"] == 0.01 and new["stake"] < 1e-9  # a repeat replaces itself, a new line has no room


def test_alerts_too_close_to_the_start_are_collected_but_not_sent():
    file = json.loads(odds_alerts.SETTINGS.read_text())
    settings = {k: v for k, v in file.items() if k != "collect"}
    soon, later = (_bet(i, 2.5, 0.01, 0.05, start=f"2026-12-24T10:0{m}:00Z") for i, m in ((1, 2), (2, 4)))
    sent, rows = odds_alerts.plan_alerts([soon, later], {}, {}, file["collect"], settings, NOW, min_ev=0.04)
    assert [a["event_id"] for a in sent] == [2] and {(r["event_id"], r["sent"]) for r in rows} == {(1, False), (2, True)}
