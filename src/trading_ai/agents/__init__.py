"""AI agents. Advisory only.

Agents may: read data, write agent_runs/evaluations/incidents analysis, propose strategy
versions, and submit order *intents*. They can never place trades, change risk limits,
or flip the kill switch. This package must not import trading_ai.risk (see tests).
"""
