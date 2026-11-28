"""The fund layer: how money is split between sleeves in each market, and a drawdown brake that only lowers risk.

Pure code (no database, no services). `risk/fund_ledger.py` applies it inside the ledger process, which owns
every balance. Paper only.
"""
