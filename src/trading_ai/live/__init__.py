"""Real-money executor (docs/LIVE_TRADING_DESIGN.md).

A separate process in its own container, never started by the supervisor. It is the only code allowed to hold broker
keys and, from a later phase, to send an order. This version is Phase 1: it can only *shadow* (work out and record what
it would have ordered). It has no broker connection and no network code.

Nothing outside this package may import it, and it imports nothing from the AI, desk, strategy or paper-ledger layers
(tests/test_safety.py).
"""

from __future__ import annotations

STAGES = ("off", "shadow", "approve", "autonomous")

# The highest stage this build can run, whatever the limits file or an arming record says. Raising it is a deliberate,
# reviewed code change made only in the phase that adds the matching capability (tests/test_safety.py pins it).
MAX_SUPPORTED_STAGE = "shadow"


def stage_rank(stage: str) -> int:
    return STAGES.index(stage)


def lowest_stage(*stages: str) -> str:
    return min(stages, key=stage_rank)
