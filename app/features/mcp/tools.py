"""The tools the MCP server offers: each one reads what an /api/v1 route reads, behind the same permission.

They call the /api/v1 routes' own functions, so an assistant sees exactly what any other app with that key sees, and a
key without a permission doesn't even see the tools that need it. Every tool only reads (readOnlyHint), which is what
lets Quill put them in its Look group: allowed without asking, and shareable with the rest of the family.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.container import Services
from app.features.keys import router as v1
from app.features.keys.service import ApiKey

# An assistant on a local model has a small context window: a day's history is summarised to this many points unless
# it asks for more, and never more than MAX_POINTS.
DEFAULT_POINTS = 48
MAX_POINTS = 500
HISTORY_FIELDS = ("pv_power", "load_power", "grid_power", "battery_power", "battery_soc")


class ToolInputError(ValueError):
    """Arguments the tool can't use. Its message is shown to the assistant so it can try again."""


Handler = Callable[[Services, ApiKey, dict[str, Any]], Awaitable[Any]]


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    scope: str | None  # the key permission it needs; None for any key
    handler: Handler
    properties: dict[str, Any] | None = None

    def listing(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": {"type": "object", "properties": self.properties or {}, "additionalProperties": False},
            "annotations": {
                "title": self.title,
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        }


# --- reading the arguments

_WHEN = (
    "A date or time in the house's time zone (2026-12-01 or 2026-12-01T18:30), or unix seconds. "
    "A date on its own means the start of that day"
)
_RANGE = {
    "start": {"type": "string", "description": f"{_WHEN}."},
    "end": {"type": "string", "description": f"{_WHEN}, except as `end`, where it means the end of that day."},
    "days": {
        "type": "integer",
        "minimum": 1,
        "maximum": 3660,
        "description": "Instead of `start`: this many days back from `end` (or from now).",
    },
}


def _when(value: Any, name: str, *, end: bool = False) -> int | None:
    """Unix seconds from a date, a local date and time, or unix seconds. None when it's left out."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ToolInputError(f"`{name}` should be a date, like 2026-12-01.")
    if isinstance(value, int | float):
        return int(value)
    text = str(value).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    try:
        if len(text) == 10:
            day = dt.date.fromisoformat(text)
            if end:
                day += dt.timedelta(days=1)
            return int(time.mktime(day.timetuple()))
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        raise ToolInputError(
            f"`{name}` should be a date, like 2026-12-01, or a date and time, like 2026-12-01T18:30."
        ) from None
    if moment.tzinfo is not None:
        return int(moment.timestamp())
    return int(time.mktime(moment.timetuple()))


def _range(args: dict[str, Any], default_days: int) -> tuple[int, int]:
    end = _when(args.get("end"), "end", end=True) or int(time.time()) + 1
    start = _when(args.get("start"), "start")
    if start is None:
        days = args.get("days", default_days)
        if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 3660:
            raise ToolInputError("`days` should be a whole number from 1 to 3660.")
        start = end - days * 86400
    if start >= end:
        raise ToolInputError("`start` should be before `end`.")
    return start, end


# --- the tools


async def _status(svc: Services, key: ApiKey, args: dict[str, Any]) -> Any:
    return await v1.ping(svc, key)


async def _live(svc: Services, key: ApiKey, args: dict[str, Any]) -> Any:
    return await v1.live(svc, key)


async def _today(svc: Services, key: ApiKey, args: dict[str, Any]) -> Any:
    return await v1.today(svc, key)


async def _history(svc: Services, key: ApiKey, args: dict[str, Any]) -> Any:
    start, end = _range(args, 1)
    points = args.get("points", DEFAULT_POINTS)
    if not isinstance(points, int) or isinstance(points, bool) or not 10 <= points <= MAX_POINTS:
        raise ToolInputError(f"`points` should be a whole number from 10 to {MAX_POINTS}.")
    fields = args.get("fields") or list(HISTORY_FIELDS)
    if not isinstance(fields, list) or not all(isinstance(f, str) for f in fields):
        raise ToolInputError('`fields` should be a list of reading names, like ["pv_power", "battery_soc"].')
    return await v1.history(svc, key, start, end, points, ",".join(fields))


async def _daily(svc: Services, key: ApiKey, args: dict[str, Any]) -> Any:
    start, end = _range(args, 30)
    return await v1.daily(svc, key, start, end)


async def _costs(svc: Services, key: ApiKey, args: dict[str, Any]) -> Any:
    start, end = _range(args, 1)
    return await v1.costs(svc, key, start, end)


async def _tariff(svc: Services, key: ApiKey, args: dict[str, Any]) -> Any:
    return await v1.tariff(svc, key)


async def _bills(svc: Services, key: ApiKey, args: dict[str, Any]) -> Any:
    return await v1.bills(svc, key)


async def _forecast(svc: Services, key: ApiKey, args: dict[str, Any]) -> Any:
    return await v1.forecast(svc, key)


async def _insights(svc: Services, key: ApiKey, args: dict[str, Any]) -> Any:
    return await v1.insights(svc, key)


async def _system(svc: Services, key: ApiKey, args: dict[str, Any]) -> Any:
    return await v1.system(svc, key)


_POWER = (
    "Power is in watts. grid_power is positive when importing from the grid and negative when exporting; "
    "battery_power is positive when the battery discharges and negative when it charges; battery_soc is a percentage."
)

TOOLS: tuple[Tool, ...] = (
    Tool(
        "get_status",
        "Connection status",
        "Whether WattsMyPower is reachable, whether the inverter is answering, what this key may read, and the time.",
        None,
        _status,
    ),
    Tool(
        "get_live_power",
        "Live power",
        "Solar, home, grid and battery power right now, the battery's charge, and today's energy totals so far "
        f"(daily_pv, daily_import, daily_export, in kWh). {_POWER}",
        "live:read",
        _live,
    ),
    Tool(
        "get_today",
        "Today at a glance",
        "The live figures and, if this key may read costs, what today has cost and saved so far.",
        "live:read",
        _today,
    ),
    Tool(
        "get_power_history",
        "Power history",
        f"Readings over a stretch of time, averaged down to about `points` rows. Defaults to the last day. {_POWER}",
        "history:read",
        _history,
        {
            **_RANGE,
            "points": {
                "type": "integer",
                "minimum": 10,
                "maximum": MAX_POINTS,
                "description": f"About how many rows to return (default {DEFAULT_POINTS}).",
            },
            "fields": {
                "type": "array",
                "items": {"type": "string"},
                "description": f"Which readings (default {', '.join(HISTORY_FIELDS)}).",
            },
        },
    ),
    Tool(
        "get_daily_totals",
        "Daily energy totals",
        "Each day's solar generated, home use, grid import and export, and battery charge and discharge, in kWh. "
        "Defaults to the last 30 days.",
        "history:read",
        _daily,
        _RANGE,
    ),
    Tool(
        "get_costs",
        "Costs and savings",
        "What each day cost and saved at the household's electricity rates. Defaults to today.",
        "costs:read",
        _costs,
        _RANGE,
    ),
    Tool(
        "get_tariff",
        "Electricity rates",
        "The electricity plan: import rates by time of day, the feed-in rate and the daily supply charge.",
        "costs:read",
        _tariff,
    ),
    Tool(
        "get_bills",
        "Bills and payback",
        "The electricity bills by billing period and how the system is paying itself back.",
        "costs:read",
        _bills,
    ),
    Tool(
        "get_forecast",
        "Solar and battery forecast",
        "The next day's expected solar generation and how the battery is expected to charge and run down.",
        "forecast:read",
        _forecast,
    ),
    Tool(
        "get_insights",
        "Insights",
        "Self-sufficiency, battery health, when grid power gets used and how the panels are performing.",
        "insights:read",
        _insights,
    ),
    Tool(
        "get_system",
        "System details",
        "The solar array and battery size, the inverter, the saved location and settings, and how much data is kept.",
        "system:read",
        _system,
    ),
)
BY_NAME = {t.name: t for t in TOOLS}


def allowed(key: ApiKey) -> list[Tool]:
    """The tools this key may use."""
    return [t for t in TOOLS if t.scope is None or t.scope in key.scopes]


def as_text(value: Any) -> str:
    """Compact JSON, since every character costs a local model context."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)
