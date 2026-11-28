"""Kronos price-path forecasting (observational unless the evaluation policy says otherwise).

Nothing in this package imports torch at module import time. The heavy runtime lives in a
separate virtualenv (`.venv-kronos`) and is imported lazily by `kronos_runner`.
"""
