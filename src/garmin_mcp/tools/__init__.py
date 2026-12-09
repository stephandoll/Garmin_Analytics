"""MCP tool packages — one module per logical group of read-only tools."""

from garmin_mcp.tools import (
    activity_tools,
    fitness_tools,
    intraday_tools,
    meta_tools,
    power_tools,
    records_tools,
    recovery_tools,
    schema_tools,
    similarity_tools,
    training_plan_tools,
)

__all__ = [
    "activity_tools",
    "fitness_tools",
    "intraday_tools",
    "meta_tools",
    "power_tools",
    "records_tools",
    "recovery_tools",
    "schema_tools",
    "similarity_tools",
    "training_plan_tools",
]
