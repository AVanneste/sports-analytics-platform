"""Expected edge of an alert: what its closing value will be, learned from past alerts.

An alert's claimed EV is measured against Pinnacle's price when it fires; its edge is what is left
at Pinnacle's closing price. Over Oct-Nov 2026 closing value was about -1.4% + 0.75 x claimed EV, and
it varied far more with the segment (tennis games +6%, soccer sides -3%), the time to kick-off and the
size of a Pinnacle drop than with the claimed EV. ``fit`` learns that from closed alerts (ridge
regression, a few dozen parameters); ``predict`` scores a new alert; ``validate`` holds out the latest
days so a model that does not rank alerts better than chance is never published.
"""
from typing import Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

ALPHA = 3.0          # ridge penalty
BOOK_ALPHA = 50.0    # heavier on the book terms: a book's correction counts as if it had 50 neutral alerts more
MOVE_ALPHA = 0.1     # scaled for fractional move magnitudes (~0.02-0.05): shrinks tiny samples without zeroing real steam
BOOKS = ("unibet", "bingoal", "goldenpalace", "ladbrokes")  # Napoleon is the baseline
MIN_SEGMENT = 100    # closed alerts a segment needs before it is "proven" (and may be sent)
HOLDOUT_DAYS = 10
MIN_SPREAD = 0.01    # top half must beat the bottom half by this much closing value on the holdout


# Napoleon's hockey totals/handicaps include overtime but were mapped to regulation time until 10 Nov 2026
# (fixed in 8640155): those rows look like +5% closing value and must never teach the score
HOCKEY_BUG = {"sport": "Hockey", "period": 6, "markets": {"total", "team_total", "spread"}, "before": "2026-11-11"}
# Tennis alerts closed at the scheduled start until 20 Nov 2026 (a43ca85), but lower-tier matches start when the
# court frees up, often hours later: their closing value was read early (13-20 Nov, clean rows: +2.1% at the
# "close", -5.5% real return over 839 bets). Those rows never train the score; tennis is re-proven on clean data.
TENNIS_EARLY_CLOSE = {"sport": "Tennis", "before": "2026-11-20T13:30"}


def segment(row) -> str:
    units = row.get("units")
    return f"{row['sport']}:{row['market']}:{units if isinstance(units, str) else ''}:{int(row.get('period') or 0)}"


def design(df: pd.DataFrame, columns: Optional[List[str]] = None) -> pd.DataFrame:
    """Feature matrix of alert rows (sport, market, units, period, ev, hrs to kick-off, drop, limit, book)."""
    seg = df.apply(segment, axis=1)
    main = (df["units"].fillna("").astype(str) == "") & (df["period"].fillna(0).astype(int) == 0)
    side = (df["sport"] == "Soccer") & main & df["market"].isin(["moneyline", "spread"])
    # archive rows are CSV text, where "no drop" is "": read as text it made every training row a drop until 23 Dec 2026
    drop = pd.to_numeric(df["dropped_from"], errors="coerce").notna().astype(float)
    hrs = df["hrs"]
    X = pd.get_dummies(seg, prefix="seg").astype(float)
    for sport in ("Soccer", "Tennis", "Basketball", "Hockey", "Volleyball", "Handball",
                  "Darts", "Snooker", "E Sports", "Football", "Rugby Union", "Cricket", "Mixed Martial Arts", "Boxing"):
        X[f"ev:{sport}"] = df["ev"] * (df["sport"] == sport)
    X["last30"] = (hrs <= 0.5).astype(float)
    X["lineup"] = ((hrs > 0.5) & (hrs <= 2)).astype(float)
    X["early"] = (hrs > 12).astype(float)
    X["last30:soccer_side"] = X["last30"] * side
    X["lineup:soccer_side"] = X["lineup"] * side
    X["drop"], X["drop:ev"] = drop, drop * df["ev"]
    X["loglimit"] = np.log(df["limit"].fillna(250).clip(lower=50)) - 6
    # Price movements since the previous scan (book lengthened vs Pinnacle shortened): separates stale-book steam from noise
    for col in ("book_move", "pin_move"):
        vals = pd.to_numeric(df[col], errors="coerce") if col in df else pd.Series(0.0, index=df.index)
        X[f"move:{col}"] = vals.fillna(0.0).clip(-0.25, 0.25)
    # The score learned on Napoleon under-rated the others on fresh data (12-13 Nov 2026: actual minus expected
    # +2.7% at Unibet over 180 alerts, +5.2% at Golden Palace over 48): those books follow Pinnacle more slowly
    for book in BOOKS:
        X[f"book:{book}"] = (df["book"] == book).astype(float) if "book" in df else 0.0
    return X if columns is None else X.reindex(columns=columns, fill_value=0.0)


def fit(df: pd.DataFrame, alpha: float = ALPHA) -> Dict:
    """Model dict from closed alerts (columns: the alert's fields, ``hrs``, ``ev_at_close``)."""
    X = design(df)
    y = df["ev_at_close"].to_numpy(float)
    A = np.column_stack([np.ones(len(X)), X.to_numpy(float)])
    penalty = np.diag([0.0] + [BOOK_ALPHA if c.startswith("book:") else MOVE_ALPHA if c.startswith("move:") else alpha for c in X.columns])  # intercept not shrunk
    w = np.linalg.solve(A.T @ A + penalty, A.T @ y)
    counts = df.apply(segment, axis=1).value_counts()
    return {"columns": list(X.columns), "intercept": float(w[0]), "coef": [float(v) for v in w[1:]],
            "segments": {k: int(v) for k, v in counts.items()}, "trained_on": int(len(df))}


def predict(model: Dict, df: pd.DataFrame) -> pd.Series:
    """Expected closing value of each alert row; NaN for a segment with fewer than MIN_SEGMENT closed
    alerts in the training data (unproven: collected, not sent)."""
    X = design(df, model["columns"])
    out = pd.Series(model["intercept"] + X.to_numpy(float) @ np.array(model["coef"]), index=df.index)
    proven = df.apply(segment, axis=1).map(lambda s: model["segments"].get(s, 0) >= MIN_SEGMENT)
    return out.where(proven)


def validate(df: pd.DataFrame, holdout_days: int = HOLDOUT_DAYS) -> Dict:
    """Train on all but the latest ``holdout_days`` days, score those days: does the top half of
    alerts by score close better than the bottom half, and by how much?"""
    day = pd.to_datetime(df["captured_at"].str[:10])
    cut = day.max() - pd.Timedelta(days=holdout_days)
    train, test = df[day <= cut], df[day > cut]
    if len(train) < 500 or len(test) < 100:
        return {"ok": False, "reason": f"too little data ({len(train)} train, {len(test)} test)"}
    model = fit(train)
    score = predict(model, test)
    scored = test[score.notna()].assign(score=score.dropna())
    if len(scored) < 100:
        return {"ok": False, "reason": "too few scored holdout alerts"}
    half = len(scored) // 2
    top, bottom = scored.nlargest(half, "score"), scored.nsmallest(half, "score")
    spread = float(top["ev_at_close"].mean() - bottom["ev_at_close"].mean())
    return {"ok": spread >= MIN_SPREAD, "spread": spread, "top": float(top["ev_at_close"].mean()),
            "bottom": float(bottom["ev_at_close"].mean()), "n_train": int(len(train)), "n_test": int(len(scored)),
            "above_3": float(scored[scored["score"] >= 0.03]["ev_at_close"].mean()) if (scored["score"] >= 0.03).any() else None}


BET = ["sport", "home", "away", "market", "period", "units", "side", "line", "selection", "book"]


def moved_start(df: pd.DataFrame) -> pd.Series:
    """Rows of a bet archived with more than one start: a postponed game (tennis "not before" times)
    closed at its old start before 20 Nov 2026, so its closing value was read hours early."""
    if df.empty or "start" not in df or any(c not in df for c in BET):  # only archive rows identify a bet
        return pd.Series(False, index=df.index)
    keys = df[BET].astype(object).fillna("").astype(str)  # pandas 3 keeps NaN through astype(str)
    return df.assign(_k=keys.agg("|".join, axis=1)).groupby("_k")["start"].transform("nunique") > 1


def closed_frame(rows: Iterable[Dict]) -> pd.DataFrame:
    """Archive rows (dicts of CSV strings) as the numeric frame ``fit`` and ``validate`` read."""
    df = pd.DataFrame(list(rows))
    if df.empty:
        return df
    for c in ("ev", "ev_at_close", "limit", "price"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    for c in ("book_move", "pin_move"):
        if c in df:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df["period"] = pd.to_numeric(df["period"], errors="coerce").fillna(0).astype(int)
    df["hrs"] = (pd.to_datetime(df["start"], utc=True) - pd.to_datetime(df["captured_at"], utc=True)).dt.total_seconds() / 3600
    df["units"] = df["units"].where(df["units"].notna(), None)
    df = df[df["ev_at_close"].notna() & (df["hrs"] > 0)]
    bug = ((df["sport"] == HOCKEY_BUG["sport"]) & (df["period"] == HOCKEY_BUG["period"]) & df["market"].isin(HOCKEY_BUG["markets"])
           & (df["captured_at"].str[:10] < HOCKEY_BUG["before"]))
    early = (df["sport"] == TENNIS_EARLY_CLOSE["sport"]) & (df["captured_at"] < TENNIS_EARLY_CLOSE["before"])
    df = df[~bug & ~early & ~moved_start(df)]
    if "sent" in df:  # every collected alert teaches the model, whether or not it was sent
        df = df.drop(columns=["sent"])
    return df.reset_index(drop=True)
