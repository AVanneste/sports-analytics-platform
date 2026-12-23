"""Trial of a tree-based edge score against the live one (sports_common/edge_score.py), started 23 Dec 2026.

In a back-test on 20 Nov - 23 Dec 2026 gradient-boosted trees picked alerts closing about 2 points better than the
live ridge score at equal volume. The archive holds each alert as it was when it fired, so the weekly report can
repeat that comparison on alerts from after the design was frozen: ``score_weeks`` trains on what had closed before
each week and scores that week. Keep the features and settings below as they are until the trial ends.
"""
from datetime import datetime, timedelta
from typing import Dict, List

import numpy as np
import pandas as pd

TRIAL_START = "2026-12-24"
MIN_ALERTS = 150  # settled comparisons below this say nothing
CATEGORIES = ("sport", "market", "units", "book", "period")


def _features(df: pd.DataFrame, categories: Dict[str, Dict[str, int]]) -> pd.DataFrame:
    number = lambda c: pd.to_numeric(df[c], errors="coerce")
    X = pd.DataFrame({"ev": df["ev"], "price": df["price"], "fair": number("fair_prob"), "hrs": df["hrs"],
                      "loglimit": np.log(df["limit"].clip(lower=50)), "drop": number("dropped_from").notna().astype(float),
                      "book_move": number("book_move"), "pin_move": number("pin_move"), "line": number("line"),
                      "books": df["books"].fillna("").astype(str).str.count(":")})
    for c in CATEGORIES:
        X[c] = df[c].fillna("").astype(str).map(categories[c]).astype(float)  # unseen: missing, which trees handle
    return X


def fit_predict(train: pd.DataFrame, test: pd.DataFrame) -> np.ndarray:
    from sklearn.ensemble import HistGradientBoostingRegressor  # only the weekly report needs scikit-learn
    categories = {c: {v: i for i, v in enumerate(sorted(train[c].fillna("").astype(str).unique()))} for c in CATEGORIES}
    model = HistGradientBoostingRegressor(max_iter=200, learning_rate=0.05, min_samples_leaf=100, l2_regularization=10, random_state=0)
    return model.fit(_features(train, categories), train["ev_at_close"]).predict(_features(test, categories))


def score_weeks(df: pd.DataFrame, start: str = TRIAL_START) -> pd.DataFrame:
    """The alerts captured since ``start`` with a ``trees`` score, each week scored by a model trained on earlier
    ones. ``df``: edge_score.closed_frame of the archive."""
    out: List[pd.DataFrame] = []
    lo, last = datetime.fromisoformat(start), df["captured_at"].max()
    while lo.isoformat()[:10] <= last[:10]:
        hi = lo + timedelta(days=7)
        a, b = lo.isoformat()[:10], hi.isoformat()[:10]
        train, test = df[df["start"] < a], df[(df["captured_at"] >= a) & (df["captured_at"] < b)]
        if len(train) and len(test):
            out.append(test.assign(trees=fit_predict(train, test)))
        lo = hi
    return pd.concat(out) if out else df.iloc[:0].assign(trees=np.nan)


def compare(scored: pd.DataFrame, min_edge: float) -> str:
    """Both scores picking the same number of alerts from ``scored`` (already cut to the owner's other filters):
    the live score takes those at ``min_edge`` or better, the trees their best equally many."""
    live = pd.to_numeric(scored["edge"], errors="coerce")
    picked = scored[live >= min_edge]
    if len(picked) < MIN_ALERTS:
        return f"New-score trial: {len(picked)} alerts since {TRIAL_START}, too few to compare (needs {MIN_ALERTS})."
    trees = scored[live.notna()].nlargest(len(picked), "trees")
    text = lambda name, g: (f"{name}: closing value {100 * g['ev_at_close'].mean():+.1f}%, real ROI {100 * g['pnl'].mean():+.1f}% "
                            f"on {g['pnl'].notna().sum()} settled")
    same = trees.index.isin(picked.index).mean()
    return (f"New-score trial since {TRIAL_START}, {len(picked)} alerts each ({same:.0%} the same)\n"
            f"{text('Live score', picked)}\n{text('New score', trees)}")
