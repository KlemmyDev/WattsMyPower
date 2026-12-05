"""
Telling you when an electric car starts and stops charging (the "ev_charge_started" and "ev_charge_stopped" events),
from what its integration reads of it. Written for any car: the Tesla service feeds it today (TeslaService._charging).

A charge is told once, not each time it pauses: solar charging stops when a cloud passes and starts again after, so
"stopped" waits until the car has stayed stopped for the minutes set on that rule (10 to start with), and a car that
starts again before then is the same charge carrying on. Unplugging, or reaching its limit, ends it at once. What
each car is doing is kept in the kv table, so a restart neither repeats nor forgets a charge.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.core.database import Database

if TYPE_CHECKING:
    from app.features.notifications.service import Notifier

KV = "notify_ev"
STARTED = "ev_charge_started"
STOPPED = "ev_charge_stopped"


@dataclass(frozen=True)
class ChargeNow:
    """What a car was last read doing."""

    charging: bool
    plugged: bool
    full: bool  # reached its limit (or says it's complete)
    soc: float | None  # %
    limit: float | None  # % it charges to
    kw: float | None  # charging power
    amps: float | None
    at_home: bool | None
    why: str | None = None  # why the dashboard last started or stopped it ("spare solar"), or saw it done


@dataclass(frozen=True)
class Charged:
    """What a charge put in: kWh, and the share of it from solar or the home battery (None when not known)."""

    kwh: float | None
    solar_share: float | None = None


def _pct(v: float | None) -> str:
    return f"{v:.0f}%"


def _speed(c: ChargeNow) -> str:
    if c.kw and c.amps:
        return f"{c.amps:.0f} A ({c.kw:.1f} kW)"
    if c.kw:
        return f"{c.kw:.1f} kW"
    return f"{c.amps:.0f} A" if c.amps else ""


def started(name: str, c: ChargeNow) -> tuple[str, str]:
    """The words for a charge starting: "Model Y is charging", "Started at 45%, charging to 80%: 7 A (1.7 kW) from
    spare solar."""
    parts = []
    if c.soc is not None:
        parts.append(f"Started at {_pct(c.soc)}" + (f", charging to {_pct(c.limit)}" if c.limit is not None else ""))
    else:
        parts.append("Started charging" + (f" to {_pct(c.limit)}" if c.limit is not None else ""))
    speed = _speed(c)
    how = " ".join(x for x in (speed, f"from {c.why}" if c.why == "spare solar" else "") if x)
    body = parts[0] + (f": {how}" if how else "") + "."
    if c.why and c.why != "spare solar":
        body += f" {c.why[0].upper()}{c.why[1:]}."
    if c.at_home is False:
        body += " Away from home."
    return f"{name} is charging", body


def stopped(name: str, c: ChargeNow, soc_start: float | None, charged: Charged | None) -> tuple[str, str]:
    """The words for a charge ending: "Model Y stopped charging at 80%", "Reached its 80% limit. Charged 45% → 80%,
    20.1 kWh, 92% from solar or the home battery." """
    if c.full:
        reason = f"Reached its {_pct(c.limit)} limit" if c.limit is not None else "It's full"
    elif not c.plugged:
        reason = "Unplugged"
    elif c.why:
        reason = c.why[0].upper() + c.why[1:]
    else:
        reason = "Stopped"
    bits = []
    if soc_start is not None and c.soc is not None:
        bits.append(f"{_pct(soc_start)} → {_pct(c.soc)}")
    if charged and charged.kwh:
        bits.append(f"{charged.kwh:.1f} kWh")
        if charged.solar_share is not None:
            bits.append(f"{charged.solar_share:.0%} from solar or the home battery")
    body = reason + "." + (f" Charged {', '.join(bits)}." if bits else "")
    title = f"{name} stopped charging" + (f" at {_pct(c.soc)}" if c.soc is not None else "")
    return title, body


class ChargeAlerts:
    def __init__(self, db: Database, notifier: Notifier):
        self.db = db
        self.notifier = notifier

    def _all(self) -> dict[str, Any]:
        with self.db.reading() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (KV,)).fetchone()
        return json.loads(row[0]) if row else {}

    def _put(self, cars: dict[str, Any]) -> None:
        with self.db.writing() as conn:
            conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (KV, json.dumps(cars)))

    def observe(self, car: str, name: str, c: ChargeNow, now: float, charged: Callable[[int], Charged | None]) -> None:
        """Look at a car's latest reading: tell of a charge starting, or (once it has stayed stopped long enough, or
        at once when it's full or unplugged) ending, with what `charged(since)` says the charge put in."""
        cars = self._all()
        was = cars.get(car)
        on = dict(was) if was else None
        if c.charging:
            if on is None:
                on = {"since": int(now), "soc": c.soc}
                self.notifier.event(STARTED, *started(name, c), now)
            on.pop("stopped_at", None)
        elif on is not None:
            at = on.setdefault("stopped_at", int(now))
            wait = self.notifier.rule_values(STOPPED).get("minutes", 10) * 60
            if c.full or not c.plugged or now - at >= wait:
                self.notifier.event(STOPPED, *stopped(name, c, on.get("soc"), charged(int(on["since"]))), now)
                on = None
        if on != was:
            if on is None:
                cars.pop(car, None)
            else:
                cars[car] = on
            self._put(cars)

    def forget(self, car: str) -> None:
        cars = self._all()
        if cars.pop(car, None) is not None:
            self._put(cars)
