# Strategy and Backtest Audit — 2026-12-25

## Verdict

No strategy is certified profitable by this audit. The cached historical replay is a per-signal study, not a portfolio simulation, and the 2023–2026 interval has already been examined. Treat any positive result as a research lead, not expected returns or live approval.

## Scope and evaluation

Reviewed TITAN registration/timeframe routing, strategy generation, live signal use, and both backtest engines. The historical TITAN screen uses 50 current NIFTY 500 constituents selected by 2019 liquidity, adjusted Yahoo Finance daily bars, a 0.3% assumed round-trip cost, next-session-open entries, ATR stops/targets, and chronological train/validation/test periods. Its metrics and trade list are written to `data/backtests/historical_titan_metrics.json` and `data/backtests/historical_titan_trades.csv`.

The screen has survivorship bias, overlapping trades, no shared capital/position limits, no taxes or market impact, and no short trades. It evaluates daily-eligible rules only; the live loop calls TITAN with 5-minute and 15-minute data. Therefore it does not establish profitability of the live intraday signal set.

## Findings and changes

- Removed TITAN entries that were not distinct implementations: the purported Parabolic SAR was a five-bar midpoint test; Pairs Trading reused a single-symbol z-score; Gap Fill measured close-to-close change; Opening Range Bias reused the ORB rule; and Anchored VWAP directly reused VWAP Cross.
- Corrected the falling-RSI momentum signal to SELL and renamed it to describe the actual calculation.
- Kept timeframe matching token-exact and made historical seasonal signals use the candle date, not the machine date.
- Reworked the legacy backtest fills to use the next bar's open, OHLC stop/target handling, conservative stop-first ties, one cost per side, and no same-bar re-entry after an exit.
- Strategy proposals are not treated as successful without a configured real-data backtester. The generator does not register proposals into TITAN; generated code is not an implemented/live strategy.
- The legacy `BacktestEngine` annualizes per-trade returns as if they were daily and compounds trades from different symbols in arbitrary order. Its Sharpe/CAGR/drawdown and threshold report are not portfolio metrics; the threshold output is explicitly labeled as screening only, not live approval.
- Marketplace weights and KARMA/PPO weights are not consumed by TITAN's live aggregation. Do not count those learning loops as live alpha.

## Existing candlestick model result

The current research report (`data/backtests/candlestick_pattern_report.json`) evaluates 48,740 test samples. The pattern-plus-context model has ROC-AUC 0.500, mean selected net return -0.101%, and edge versus all days +0.022%; its clustered 95% edge interval is -0.047% to +0.095%. Validation edge is +0.033%, with an interval spanning -0.076% to +0.145%. This is indistinguishable from no edge at the reported uncertainty and does not qualify as a profitable method. The artifact correctly remains paper-ineligible; do not lower its threshold based on the few high-confidence test samples.

## Historical TITAN screen results

The completed screen logged 772,627 train, 279,131 validation, and 368,144 test signal-trades across 24 daily-eligible rules. Leading relative results, shown as mean net return per overlapping signal trade / edge versus the daily-entry baseline (clustered 95% edge interval), were:

| Rule | Validation | Test |
|---|---:|---:|
| CCI Extreme (M5) | +0.015% / +0.939% (+0.642%, +1.239%) | +0.100% / +0.905% (+0.750%, +1.065%) |
| RSI Divergence (M7) | +0.626% / +1.181% (+0.729%, +1.619%) | +0.100% / +0.711% (+0.505%, +0.928%) |
| Z-Score Reversion (M9) | -0.151% / +1.549% (+1.019%, +2.099%) | +0.063% / +1.372% (+1.123%, +1.641%) |
| Cup and Handle (B7) | +0.710% / +0.194% (-0.010%, +0.403%) | +0.041% / +0.241% (+0.122%, +0.367%) |

CCI Extreme and RSI Divergence are the most consistent research candidates in this screen: both have positive mean net returns and positive relative-edge intervals in validation and test. The Z-Score rule has strong relative edge but loses money on average in validation; Cup and Handle's validation interval includes zero. These are not verified profitable strategies: signals overlap, no capital or position constraints are applied, the daily-entry baseline is not a portfolio comparator, 24 rules were screened without multiple-testing adjustment, and the 2023–2026 test period is not pristine.

## Research recommendation

Prioritize CCI Extreme and RSI Divergence for a stricter follow-up, portfolio-level replay; keep Z-Score Reversion conditional and Cup and Handle secondary. Require positive net portfolio returns after realistic NSE charges/slippage, position and liquidity limits, and positive uncertainty bounds on an untouched forward paper period before considering live use.

Test mean-reversion rules only under defined market regimes. Do not promote calendar seasonality, LLM-generated rules, PPO/marketplace rankings, or breakout rules without independent out-of-sample evidence.
