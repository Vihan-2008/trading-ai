"""Strategy Lab: read-only research tools.

Monte Carlo portfolio risk, strategy backtests, walk-forward tuning, sensitivity sweeps, pairs trading,
statistical arbitrage and post-earnings-announcement drift. Every tool reads stored daily candles (and, for
earnings dates, public SEC filings) and returns a report. Nothing here writes to the database, sizes or
places an order, or changes a book. Results describe the past; they do not predict returns.

Overfitting and underfitting are checked everywhere a setting is chosen from data: settings are picked on
earlier bars and judged on later ones, the most recent slice is kept back as a hold-out, and the reports
include the probability of backtest overfitting (CSCV), the deflated Sharpe ratio and a comparison with
simply holding the assets.
"""
