"""Independent risk engine.

This package must never import from trading_ai.agents, trading_ai.llm,
trading_ai.orchestrator or trading_ai.strategies (enforced by tests/test_safety.py).
"""
