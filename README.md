# OmniVision Sports: football & tennis prediction engine

Outcome models for European football (9 domestic leagues, European cups, internationals) and
ATP/WTA tennis, a daily data pipeline that logs every prediction to an append-only ledger and
grades it against official results, and a React dashboard built from the pipeline's JSON export.

## Current performance (read this first)

The pipeline measures every model against the bookmaker's vig-free price on the same matches
(`python scripts/evaluate.py`). As of October 2026:

* **No model beats the market.** In the walk-forward backtest (July 2024 onwards) the football
  models trail the closing price by 0.018 log loss on 1X2, and the tennis models trail Bet365 by
  0.015 (0.03 before the October 2026 fixes).
* **The old value-bet rule lost money.** Live ledger: football 78 bets at −42% ROI while the model
  claimed +25% EV; tennis 103 bets at −14% while claiming +32%. Backtested on held-out seasons with
  real Bet365 prices it also loses (e.g. ATP −2% over 894 bets claimed at +35% EV).
* Predictions are therefore **shrunk toward the market price** with a weight fitted on validation
  data; where that weight is 0 the model adds nothing and no pick is made. Treat any remaining
  "model edge" as unproven until the closing-line value (CLV) in the report turns positive.

## How it works

```
football-data.co.uk, FotMob xG ──► features (Elo, Dixon-Coles on goals + shots + xG,
tennis-data.co.uk, Sackmann                    form, H2H, referee, serve/return) ──► calibrated
ESPN fixtures, Napoleon/Unibet/Bingoal odds,   LightGBM blended with Dixon-Coles; corners & cards
The Odds API (EU median, Pinnacle; optional)   count models ──► blend with market price
                                                                         │
            React dashboard ◄── web/public/data/sports_data.json ◄── ledgers + evaluation report
```

| Path | What lives there |
|---|---|
| `sports_common/` | Shared: secrets lookup + log redaction, crash-safe JSON ledgers, betting maths, model-vs-market evaluation, promotion gate |
| `Football/football_core/` | Data clients (football-data, ESPN, The Odds API, API-Football), features, models, ledger |
| `Tennis/tennis_core/` | Same for tennis (tennis-data.co.uk, Sackmann serve/return stats, ESPN) |
| `scripts/run_daily_pipeline.py` | Daily job: refresh data → retrain if due → predict & log → reconcile results → export |
| `scripts/evaluate.py` | Read-only report: model vs market, ROI vs claimed EV, CLV, holdout metrics |
| `scripts/backtest.py` | Walk-forward accuracy backtest of the football models on every market (see below) |
| `scripts/tune_model.py` | Walk-forward tuning of the goal, corners and cards models, confirmed on unseen seasons |
| `scripts/backtest_tennis.py`, `scripts/tune_tennis_elo.py` | The same for the tennis match-winner models and Elo ratings |
| `scripts/export_web_data.py` | Builds the dashboard payload (reads ledgers, never writes them) |
| `web/` | React + Vite + Tailwind dashboard |
| `tests/` | Offline test suite (`pytest`); `pytest -m e2e` runs the legacy network-bound checks |

### Training and promotion

* Chronological split: fit on the first 70% of matches, choose blend weights (ML vs Dixon-Coles,
  model vs market) on the next 15%, report on the last 15%, then refit on everything.
* Features use only information available before each match; `tests/test_training.py` checks this
  by truncating all data sources and asserting earlier features do not change.
* A retrained classifier replaces the deployed one only if its holdout skill against the market is
  not worse. The feature state (ratings, form) is always refreshed.

### Measuring accuracy

`scripts/backtest.py` replays every domestic league walk-forward. Each model is refitted on the
matches before each monthly cut-off (quarterly for the LightGBM stack) and predicts only the next
window. Every market is scored with log loss, Brier score, ranked probability score (1X2),
accuracy and calibration error, plus paired per-match differences with standard errors.
Bookmaker opening and closing prices are scored the same way as a yardstick. Since Nov 2026 one model,
`market_rating` (`football_core/features/market_rating.py`), learns team ratings from the closing prices of each
team's *previous* matches; the price of the match being predicted is never an input to any model. Pooled over
29,000 matches in 19 leagues (2022-2026) it scores 1.0043 log loss against 1.0152 for the deployed model and
0.9916 for the closing price, and is mixed into the live 1X2 probabilities (80/20 with the deployed model).

`scripts/tune_model.py --target goals|corners|cards` searches settings on 2022/23–2023/24 and
then compares the winner with the current defaults on 2024/25 onwards. Settings are adopted only
if they win on those unseen seasons.

```bash
python scripts/backtest.py --from 2024-07-01                    # every model, every domestic league
python scripts/backtest.py --leagues EPL --models dixon_coles stacked production props_count
python scripts/tune_model.py --target cards
```

Log loss on the unseen 2024/25+ seasons (9 leagues, 6,287 matches; lower is better):

| Market | League base rate | Before (main) | Now | Bookmaker closing price |
|---|---|---|---|---|
| 1X2 | 1.0761 | 0.9851 | **0.9833** | 0.9650 |
| Over/Under 2.5 | 0.6863 | 0.6790 | **0.6760** | 0.6682 |
| Both teams to score | 0.6882 | 0.6874 | **0.6860** | – |
| Exact score (Dixon-Coles) | 3.0723 | 2.9229 | **2.9089** | – |
| Corners over 9.5 | 0.6887 | 0.6903 | **0.6828** | – |
| Cards over 3.5 | 0.6741 | 0.6760 | **0.6626** | – |

What moved the numbers:
- **Goals:** time decay, shrinkage and a shots-on-target signal were tuned walk-forward.
- **xG:** FotMob's (Opta) expected goals feed nine leagues; the top five have Understat's up to October 2026
  (`football_core/data/fotmob_xg.py`). On those four, from 2024/25 (2,533 matches), xG improves
  1X2 log loss by 0.0036 ± 0.0008 and exact-score log loss by 0.0042 ± 0.0013.
- **Promoted teams:** they now start below the league average.
- **Corners and cards:** heavily shrunk team count models (with a referee factor for cards)
  replaced the heuristics.

LightGBM now adds almost nothing on top of Dixon-Coles: its blend weights are small, and 1X2 log
loss is the same with or without it. A Dixon-Coles + Elo stacker was tested and not adopted.
The bookmaker closing price is still clearly better, by 0.018 on 1X2.

Tennis match winner, both tours, July 2024 onwards (11,646 matches):

| Model | Log loss | Accuracy |
|---|---|---|
| Ranking only | 0.6309 | 63.6% |
| Tuned Elo alone | 0.6204 | 64.9% |
| Deployed before (history from 2023) | 0.6218 | 64.7% |
| **Now** (history from 2014, trained from 2018) | **0.6054** | **66.5%** |
| Bet365 price (yardstick) | 0.5908 | 68.0% |

Most of the tennis gain comes from a longer history: building ratings and form from 2014 instead
of 2023. Two things were measured and left out because they add nothing to LightGBM: a tuned Elo
feature, and the Sackmann serve/return stats.

Player ages now come from Wikidata birth dates matched to tennis-data names
(`tennis_core/data/birthdates.py`, refreshed weekly). That covers 98% of matches, up from 5-9% with
the old hand-kept table. On the same window the age difference then improves log loss by
0.0013 ± 0.0007 (ATP 0.0019, WTA 0.0008). Absolute ages were also tried and added nothing.

Court speed (Tennis Abstract's surface speed ratings, previous edition of each tournament, 96% of
ATP matches) was tested the same way and not adopted: 0.00026 ± 0.00025 better, within noise; a
speed × serve-hold interaction was worse.

Football weather (Open-Meteo daily rain, wind and temperature at each home stadium, 96% of matches)
was tested as an adjustment to the Dixon-Coles Over 2.5 and BTTS probabilities, fitted on
2022/23-2023/24 and scored on 2024/25 onwards (6,006 matches): Over 2.5 -0.0005 ± 0.0006, BTTS
+0.0001 ± 0.0005. Within noise, so not adopted.

### Ledgers

* `Football/data/cache/predictions_tracker.json` and `Tennis/data/tracker/predictions_archive.json`.
* Writes are atomic with a daily backup in `backups/` next to each file; a corrupt ledger stops the
  pipeline instead of being replaced.
* Settled records are immutable. Opening odds and the first value pick are frozen at the first log;
  the latest pre-match prices are kept, and `closing_odds` (see below) is the CLV reference.
* **Prices are Belgian bookmakers'**, Napoleon first. Napoleon runs on Superbet's platform and its
  odds come from Superbet's public offer API (`sports_common/superbet.py`,
  `football_core/data/napoleon.py`); Unibet.be and Bingoal come from Kambi's public feed
  (`football_core/data/kambi.py`). A selection uses Napoleon's price where Napoleon lists the
  match, else the best of Unibet and Bingoal (`sports_common/belgian_prices.py`); a pick notes the
  book and, when another book pays at least 3% more, which one ("Unibet pays 1.98"). All books'
  prices stay in `belgian_books`; the price used before (European median or DraftKings) and
  Pinnacle's price from The Odds API are kept in `reference_odds`. Tennis match-winner prices come
  from the same sources (`tennis_core/data/kambi_tennis.py`), also for the ESPN fallback fixtures.
* **BTTS against the market** (closing prices from OddsPortal, 2024/25 onwards, 97-100% of matches):
  on 3,542 held-out matches the BTTS model scored 0.6852 log loss against the market's 0.6805, and
  blending them with validation-fitted weights was worse than the market alone (233 backtested bets,
  -6.4% ROI). BTTS therefore follows the market price and produces no value picks; each retrain
  re-checks it and enables BTTS for a league only if the blend beats the market on the test window
  by more than two standard errors (`train.gate_btts`).
* **BTTS prices** come from OddsPortal (`scripts/scrape_oddsportal_btts.py`), which refuses
  datacenter addresses, so a systemd user timer on the home machine refreshes the current season
  weekly and pushes the CSVs (`bash scripts/home/install_btts_timer.sh`; it skips itself unless the
  connection appears in Germany, Austria or the Netherlands, where OddsPortal lists enough books).
* **Closing prices:** `.github/workflows/odds_collector.yml` runs hourly and appends the three books'
  prices for matches kicking off within 75 minutes to the `odds-archive` branch (`scripts/collect_odds.py`).
  The daily run stores each match's last snapshot before kick-off as `closing_odds`. Tennis
  singles are snapshotted the same way (`snapshots/tennis/`), so tennis CLV is measured against
  the closing price too.
* Football probabilities are fractions; tennis probabilities, EV and edge are stored in percent.

## Setup

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"            # project + exactly pinned dependencies (see pyproject.toml)
python -m pytest                   # offline tests
cd web && npm ci && npm run dev    # dashboard at http://localhost:3000
```

API keys are optional; without them the free ESPN / tennis-data.co.uk sources are used. Put them in
`.env` at the repository root (never in code):

```
ODDS_API_KEY=...
API_FOOTBALL_KEY=...
```

For the scheduled GitHub Action, add the same names as repository secrets.

## Running

```bash
python scripts/run_daily_pipeline.py      # full daily run (what CI does)
python scripts/evaluate.py                # honest performance report
python Football/run_pipeline.py --all     # manual full football retrain
python Tennis/run_pipeline.py --all       # manual full tennis retrain
```

Daily automation (`.github/workflows/daily_update.yml`) commits the updated ledgers, data, payload
and, on retrain days, models. It is triggered at 05:00 UTC by an external scheduler (cron-job.org
calling GitHub's workflow_dispatch API with a token limited to this repo's Actions). GitHub's own
schedule (00:37 UTC, which GitHub starts hours late) is only a backup. A run skips itself when
today's run already succeeded; use "Run workflow" with *force* to run again. The odds collector
(`odds_collector.yml`) needs a second cron-job.org job: every hour, the same dispatch call with
`odds_collector.yml` in the URL and the body `{"ref": "main"}`; GitHub's hourly schedule is its backup.

Retraining happens weekly (`RETRAIN_WEEKDAY`, default Monday UTC), when forced (`FORCE_RETRAIN=1` or `--force-retrain`), or when a deployed model is
missing, stale or from an older feature schema; `SKIP_RETRAIN=1` disables it. Between retrains the
feature state is rebuilt in memory, so no model files change.

## Known data issues

* The **Sackmann** mirror used for serve/return stats stops in May 2026 and has no WTA data. Walk-forward,
  those stats add nothing measurable to the match-winner model.
* **European cup ties across leagues** are priced from the Opta Power Rankings, one 0-100 scale for
  about 14,000 clubs (`football_core/data/opta_power.py`, refreshed daily, snapshots archived under
  `data/raw/opta_power/`). Rating points are turned into goals with the within-league slope of our
  Dixon-Coles strengths (0.086 log-goals per point, 0.079-0.096 in every league). Opta keeps no
  rating history, so this cannot be backtested yet. On the 31 settled cup ties in our ledger it
  scored a 1X2 log loss of 0.79, against 1.06 for what we logged before; current ratings already
  include those results. These ties stay low confidence and never value picks until a season of
  snapshots can be checked against results. Ties with a club Opta cannot match still show the market's prices.
* Internationals have no historical prices, so their model has never been validated against the
  market and produces no value picks.
