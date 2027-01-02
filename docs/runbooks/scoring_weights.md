# Scoring weight configuration runbook

This runbook describes the v1 asset-class scoring weight files and safe tuning steps.

## Files and schema

- Directory: `config/scoring_weights/`
- One TOML file per launch asset class.
- Required top-level keys:
  - `asset_class` (string)
  - `version` (string, `v1` default)
  - `[weights]` table
- Required weight keys:
  - `performance_consistency`
  - `risk_adjusted_returns`
  - `operational_quality`
  - `transparency`
  - `team_experience`

Validation rules:
- Each weight must be numeric between `0` and `1`.
- Required keys must be complete (no missing/extra component names).
- Weights must sum to `1.0`.
- All launch classes must have files: `equity_market_neutral`, `quant`, `multi_strat`, `credit_long_short`, `macro`, `trend_following`, `credit_relative_value`, `activist`.

## Accepted inbound aliases

Inbound labels are normalized to canonical v1 launch asset-class keys before scoring (matching `docs/INV_MAN_INTAKE_PLAN_V1.md` and `ASSET_CLASS_ALIASES` in `src/inv_man_intake/scoring/weights.py`). Do not create TOML files named after aliases; unmapped labels are deterministic validation errors.

- `equity`, `equity_l_s`, `long_short_equity`, `equity_long_short` -> `equity_market_neutral`
- `quantitative` -> `quant`
- `multi_strategy`, `multi_asset` -> `multi_strat`
- `credit`, `credit_ls`, `credit_l_s` -> `credit_long_short`
- `cta`, `managed_futures` -> `trend_following`
- `relative_value_credit`, `distressed_credit` -> `credit_relative_value`
- `event_driven` -> `activist`

## Default rationale (v1)

- `equity_market_neutral`: prioritizes `performance_consistency` (0.30) and `risk_adjusted_returns` (0.25), with equal secondary weights on `operational_quality`, `transparency`, and `team_experience` (0.15 each).
- `quant`: weights `risk_adjusted_returns` (0.30) highest and `performance_consistency` (0.27) close behind, followed by `transparency` (0.16) and `team_experience` (0.15), with `operational_quality` lowest (0.12).
- `multi_strat`: leads with `performance_consistency` (0.27) and `risk_adjusted_returns` (0.23), paired with elevated `operational_quality` (0.20) and `team_experience` (0.18) for multi-pod platform governance, and lowest weight on `transparency` (0.12).
- `credit_long_short`: weights `risk_adjusted_returns` (0.30) highest ahead of `performance_consistency` (0.25) and elevated `operational_quality` (0.20), with moderate `transparency` (0.15) and lowest weight on `team_experience` (0.10).
- `macro`: weights `performance_consistency` (0.28) and `risk_adjusted_returns` (0.27) nearly evenly, assigns the highest `team_experience` weight in v1 (0.20), and places lower weight on `operational_quality` (0.15) and `transparency` (0.10).
- `trend_following`: puts the strongest v1 emphasis on `risk_adjusted_returns` (0.33) followed by `performance_consistency` (0.22), with equal secondary weights on `operational_quality`, `transparency`, and `team_experience` (0.15 each).
- `credit_relative_value`: balances `risk_adjusted_returns` (0.26) and `performance_consistency` (0.24) alongside the highest `operational_quality` weight in v1 (0.22) for valuation and trade-operations complexity, with `transparency` and `team_experience` tied lowest (0.14 each).
- `activist`: uses the most balanced v1 spread, led by `performance_consistency` (0.24) and `risk_adjusted_returns` (0.21), with equal emphasis on `operational_quality` (0.20) and the highest `transparency` weight in v1 (0.20), and `team_experience` lowest (0.15).

## Tuning procedure

1. Update one asset class file at a time.
2. Keep all component names present and ensure total equals `1.0`.
3. Run `pytest -q tests/scoring/test_weights_config.py --no-cov`.
4. If adjusting strategy behavior, pair with regression updates in scoring engine tests.
5. Record rationale and date in PR summary for reproducibility.
