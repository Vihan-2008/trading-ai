"""Investing and trading modes: user configuration, schedules and deterministic planners.

Nothing here touches the database or a model. Every number that reaches an order (allocation,
size, stop, target) is computed here; the AI desk can only choose among, defer or shrink these.
"""
