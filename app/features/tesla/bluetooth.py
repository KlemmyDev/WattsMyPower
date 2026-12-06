"""
A Tesla over this server's Bluetooth: read and commanded locally, with no account or cloud in between. The car's own
vehicle-command protocol (signed and encrypted sessions over BLE), through tesla-fleet-api.

Pairing: the dashboard makes a key of its own (kept in the database, never shown), and asks the car to add it in one
of two roles (ROLES): a *charging manager*, which can read the car's charge and start, stop and set charging, and
nothing else (no unlocking, no driving), but can't wake the car; or a *driver*, as a phone key is, which can wake it
(so charging from solar can start a car that's fallen asleep plugged in), and could also unlock and drive it. The car
only takes it once someone sitting in the car taps a key card on the console. A car is found by
the name it broadcasts, worked out from its VIN, so the VIN is all there is to type.

Its security computer always answers without waking it (whether it's asleep, and whether its charge port is open);
its charge is read only from an awake car, and reading it keeps the car awake. So how much is read follows how
closely the service follows the car (app.features.tesla.control.readiness):

    active  charging (so awake anyway): its charge every read
    ready   it could start charging soon: its charge every read, woken if it's asleep (and its port isn't closed),
            so it starts and follows the sun without waiting on it to wake
    quiet   no chance of charging soon: left to sleep. Its charge is read at most every QUIET_READ seconds, and
            only while it's awake, or when its charge port has opened or closed since (plugged in or out)
    night   quiet, with the sun down: never woken, and checked every half hour. Its charge is read only while it's
            awake and plugged in (charging, say on a schedule: then it's followed as active), or when it's just come
            back in range, been sent a command, or been plugged in or out; an asleep car is left be. The household
            wakes it from the EV page if they want it read (refresh_details)

Asleep, its last charge reading stands, a closed charge port says it's unplugged and an open one that it's plugged
in (and an asleep car isn't charging, whatever it last said). A car with no charge reading yet (the dashboard has just
started) is woken once to be read, unless its port is closed; so, by day, is one plugged in since its charge was read
(it fell asleep before the dashboard read it, say with every connection taken by the phones around it as it was
plugged in): its last reading is from before, its level and whether it's full along with it. A read that's to wake the
car wakes it before asking for its charge (asking alone never wakes it), as a command does, and it's given
WAKE_SECONDS to wake. A car that doesn't wake isn't woken again for a while, longer each time
it misses in a row (WAKE_BACKOFF): a driver's key can miss once (the car slow to come up after a long sleep), so it's
tried again within a minute; a charging manager's key may not be allowed to wake it at all, so it soon settles at half
an hour. Until then it's only checked without waking it, and its charge is read once it's awake anyway (charging, in
use, or woken from the Tesla app). A link held open is let go after a wake that failed over it, so the next try
starts afresh. A car that isn't heard is out of range: not at home, or too far from the server. Listening for
one (the scan) reaches nothing in it, so the service looks for an away car often, to read it soon after it's back.

Each read or command is one conversation: find the car, connect, talk, disconnect; one at a time with anything else
on the radio (app.core.bluetooth). One whose link couldn't be made, or dropped before anything reached the car, is had
again once from the start (ATTEMPTS). One that couldn't connect has BlueZ forget the car first (_forget), so a stale
record of it (its services from before a software update, or a link never let go of) can't fail every try after.
Everything here is blocking.

A Tesla takes only a few Bluetooth connections at once (about three), and each phone or watch with its key holds one
while it's near the car. With them all taken the car still broadcasts, but won't take another: connecting waits its
full time for an offer that never comes (the car is *busy*, TeslaError.busy), and the service eases off trying. So
while a car is plugged in at home by day (or charging), the link is held open after a read (`hold`): the dashboard
keeps its place, each read is quick (no finding and connecting first), and a phone that comes in range is the one
left out. The car lets go of an idle link after a while even with the keepalive, so it's made again at the next read.
Every conversation runs on one event loop in a thread of its own (so a held link outlives the conversation that made
it); on a Mac each conversation is a process of its own, so nothing is held there.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import functools
import hashlib
import itertools
import logging
import re
import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from typing import Any, Protocol

from app.core.bluetooth import run_alone, unavailable
from app.features.tesla import details
from app.features.tesla.client import COMMANDS, VIN, CarAsleep, TeslaError
from app.features.tesla.control import QUIET_READ

log = logging.getLogger(__name__)

SCAN_SECONDS = 12  # to hear the car's broadcast
# How long the car gets to answer each message (tesla-fleet-api waits 5 s for a reading and 2 s for a command's
# acknowledgement): longer, as the server may be some way from the car, through walls.
REPLY_SECONDS = 12
ACK_SECONDS = 8
# A link that couldn't be made or dropped (the car heard, but busy, or the server's Bluetooth still letting go of the
# last one) is tried again, after a pause: nothing reached the car, so a command can't happen twice.
ATTEMPTS = 2
RETRY_PAUSE = 3.0
# While a link is held open: a trivial read this often, so the car doesn't drop it as idle (it does after ~40 s).
KEEPALIVE_SECONDS = 20.0
# bleak-retry-connector's word for a connect that waited its full time: the car offered no connection.
BUSY = "timed out"
BUSY_MESSAGE = (
    "The car isn't taking Bluetooth connections right now. A Tesla allows about three at once, and each phone or watch "
    "with its key uses one while it's nearby. Once one moves out of range, the dashboard can connect."
)
HANG_UP_SECONDS = 5.0  # to disconnect once done: what was read stands whether or not it went cleanly
FORGET_SECONDS = 10.0  # for BlueZ to forget the car after connecting failed (_forget)
# Seconds the car isn't woken again after it didn't wake, by how many times in a row it hasn't (the last for any more).
WAKE_BACKOFF = (60, 180, 600, 1800)
WAKE_SECONDS = 60.0  # for the car to wake: its infotainment computer can take a while to come up after a long sleep
WEAK_RSSI = -85  # dBm: a signal below this is weak (the car at the edge of range)
FAIR_RSSI = -72
PAIR_SECONDS = 150  # to get in the car and tap the key card
ROLES = ("charging_manager", "driver")  # the key's role in the car (see the module's docstring)
DETAILS_EVERY = 900  # seconds between reads of a car's details (app.features.tesla.details) while it's awake
DETAILS_ACTIVE = 300  # while it's charging or ready to (awake anyway)
EXTRAS_PER_READ = 2  # groups of details read at most with each read, so a command never waits long behind one
# What a command the car took changes in its charge reading, kept until it's read again: the field, and the param.
TOOK = {"set_charging_amps": ("charge_current_request", "amps"), "set_charge_limit": ("charge_limit_soc", "percent")}
REFUSED_RETRY = 86400  # a group the key may not read is asked for again after this
# Each group of details over Bluetooth: the car's own vehicle-data requests, one at a time (two at once can be more
# than a Bluetooth message holds), and where each answer is.
READS: dict[str, tuple[tuple[str, str], ...]] = {
    "schedule": (
        ("CHARGE_SCHEDULE_STATE", "charge_schedule_state"),
        ("PRECONDITIONING_SCHEDULE_STATE", "preconditioning_schedule_state"),
    ),
    "climate": (("CLIMATE_STATE", "climate_state"),),
    "security": (("CLOSURES_STATE", "closures_state"),),
    "tyres": (("TIRE_PRESSURE_STATE", "tire_pressure_state"),),
    "driving": (("DRIVE_STATE", "drive_state"),),
    "software": (("SOFTWARE_UPDATE_STATE", "software_update_state"), ("LEGACY_VEHICLE_STATE", "legacy_vehicle_state")),
    "media": (("MEDIA_STATE", "media_state"),),
}
MODELS = {"3": "model3", "Y": "modely", "S": "models", "X": "modelx", "C": "cybertruck"}  # the VIN's 4th letter


def ble_name(vin: str) -> str:
    """The name a car broadcasts over Bluetooth: from its VIN, so it can be found without being told its address."""
    return "S" + hashlib.sha1(vin.encode()).hexdigest()[:16] + "C"


def car_type(vin: str) -> str | None:
    """Tesla's car_type from the VIN (Bluetooth doesn't say): "modely" for a 7SAY… or 5YJY… VIN."""
    return MODELS.get(vin[3]) if len(vin) == 17 else None


def new_key() -> str:
    """A new private key for this server (NIST P-256, as the car's protocol wants), as PEM."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def fingerprint(pem: str) -> str:
    """A short name for the key, to tell it apart in the car's list of keys: the start of its public key's hash."""
    from cryptography.hazmat.primitives import serialization

    key = serialization.load_pem_private_key(pem.encode(), None)
    raw = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return hashlib.sha256(raw).hexdigest()[:8]


class Radio(Protocol):
    """Conversations with a car (Bleak, below; app.features.tesla.mock in mock mode). Each raises TeslaError."""

    def read(
        self,
        vin: str,
        key: str,
        charge: bool,
        wake: bool,
        plugged: bool | None,
        extras: tuple[str, ...] = (),
        wake_for_extras: bool = False,
        hold: bool | None = None,
    ) -> dict[str, Any]:
        """{heard, asleep, port_open, status, charge_state, extras, refused, held}: whether it was heard; whether it's asleep
        and its charge port is open (None when unknown); its security computer's status, in words (details' status
        group); its charge (Tesla's charge_state) when it's awake and either `charge` or its port no longer says
        what `plugged` (what was last known) does, or with `wake`, when it's asleep with the port not closed (waking
        it); and the details groups in `extras` ({group: {field: message as a dict}}), read only while it's awake,
        unless `wake_for_extras` (then it's woken), with those its key may not read in `refused` ({group: why}).
        `hold`: keep the link open after (`held` says it was), if the car's plugged in; False hangs up one that's
        held; None leaves it as it is."""
        ...

    def command(self, vin: str, key: str, name: str, params: dict[str, Any]) -> bool: ...

    def probe(self, vin: str, key: str) -> bool:
        """Whether the car already knows the key. Raises TeslaError when it isn't heard."""
        ...

    def pair(self, vin: str, key: str, seconds: float, role: str = "charging_manager") -> str | None:
        """Ask the car to add the key in `role` (ROLES), and wait for the key card to be tapped: the car's name, if it
        says."""
        ...


class BluetoothClient:
    """The cars paired with this server, read and commanded over Bluetooth (app.features.tesla.client). Keeps each
    car's last charge reading and details, which stand while the car sleeps. Details are read along with the charge,
    only while the car is awake: every DETAILS_ACTIVE seconds while it's charging or ready to, else with the quiet
    hourly read, so they never keep it awake on their own."""

    def __init__(
        self,
        key: str,
        vins: Callable[[], list[str]],
        radio: Radio,
        clock: Callable[[], float] = time.time,
        kept: dict[str, Any] | None = None,
        keep: Callable[[dict[str, Any]], None] | None = None,
    ):
        """`kept`: each car's last charge reading, as `keep` was last given it ({vin: [when, charge_state]}), so after
        a restart the car's level, limit and current still show (an asleep car isn't woken to read them)."""
        self.key = key
        self.vins = vins
        self.radio = radio
        self.clock = clock
        self.keep = keep
        self.names: dict[str, str] = {}
        self._charge: dict[str, tuple[float, dict[str, Any]]] = {  # vin -> (when, charge_state)
            vin: (float(at), dict(charge)) for vin, (at, charge) in (kept or {}).items()
        }
        self._status: dict[str, tuple[float, dict[str, Any]]] = {}  # vin -> (when, the security computer's status)
        self._extras: dict[str, dict[str, tuple[int, dict[str, Any]]]] = {}  # vin -> group -> (when, raw)
        self._refused: dict[str, dict[str, tuple[int, str]]] = {}  # vin -> group -> (when, why)
        self._gone: set[str] = set()  # cars not heard last time: back in range, their charge is read at once
        self._no_wake: dict[str, float] = {}  # vin -> until when it isn't woken (it didn't wake last time)
        self._missed: dict[str, int] = {}  # vin -> how many times in a row it didn't wake (WAKE_BACKOFF)
        self._stale: set[str] = set()  # cars sent a command since their charge was read: read it at the next read
        # Cars whose charge port has opened or closed since their charge was read (plugged in or out while the
        # dashboard wasn't looking): what's kept is from before, so it's read at the next read, and by day woken for.
        self._behind: set[str] = set()
        self._linked: set[str] = set()  # cars whose link was held open after their last read

    def vehicles(self, want: dict[str, str] | None = None) -> list[dict[str, Any]]:
        """Each car, read as closely as `want` says (quiet when it doesn't say); one it says to "skip" isn't
        talked to at all (the service looking only for the cars that are away)."""
        return [self._vehicle(vin, w) for vin in self.vins() if (w := (want or {}).get(vin, "quiet")) != "skip"]

    def _due(self, vin: str, every: float) -> tuple[str, ...]:
        """The details groups to read with this read, if the car's awake: those not read for `every` seconds (and
        not refused lately)."""
        now = self.clock()
        have = self._extras.get(vin, {})
        refused = self._refused.get(vin, {})
        return tuple(
            g
            for g in details.EXTRAS
            if now - have.get(g, (0, {}))[0] >= every and now - refused.get(g, (0, ""))[0] >= REFUSED_RETRY
        )

    def _vehicle(self, vin: str, want: str) -> dict[str, Any]:
        now = self.clock()
        at, charge = self._charge.get(vin, (0.0, None))
        plugged = None if charge is None else charge.get("charging_state") not in ("", "Disconnected")
        behind = vin in self._behind
        extras: tuple[str, ...] = ()
        if want == "night":
            read = plugged is not False or vin in self._gone or vin in self._stale or behind  # only if it's awake
            wake = False
        elif want == "quiet":
            read = charge is None or now - at >= QUIET_READ or vin in self._gone or vin in self._stale or behind
            wake = charge is None or behind
            extras = self._due(vin, 0) if read else ()  # along with the hourly read, never on their own
        else:
            read, wake = True, want == "ready" or charge is None or behind
            extras = self._due(vin, DETAILS_ACTIVE if want == "active" else DETAILS_EVERY)[:EXTRAS_PER_READ]
        if wake and now < self._no_wake.get(vin, 0):
            wake = False  # it didn't wake last time: left asleep, its charge read once it's awake anyway
        # By day (or while it's charging), plugged in or not known to be unplugged: the link's held open after, so
        # the dashboard keeps its place among the few connections the car takes (see the module's docstring).
        hold = want != "night" and (plugged is not False or behind)
        r = self.radio.read(vin, self.key, read, wake, plugged, extras, hold=hold)
        if r.get("held"):
            self._linked.add(vin)
        else:
            self._linked.discard(vin)
        if r.get("wake_failed"):
            missed = self._missed[vin] = self._missed.get(vin, 0) + 1
            self._no_wake[vin] = now + WAKE_BACKOFF[min(missed, len(WAKE_BACKOFF)) - 1]
        elif r.get("charge_state") is not None:
            self._no_wake.pop(vin, None)
            self._missed.pop(vin, None)
        return self._row(vin, r, "ready" if want == "ready" else "plugged" if behind else "first")

    def _row(self, vin: str, r: dict[str, Any], why: str | None = None) -> dict[str, Any]:
        """What was read of a car (radio.read's answer), with what's kept from before, as vehicles() gives it. With
        `woke`: why, when reading it woke it (the service logs it)."""
        now = self.clock()
        at, charge = self._charge.get(vin, (0.0, None))
        if not r.get("heard"):
            self._gone.add(vin)  # it's left (or out of range): what's kept is from before
        if r.get("charge_state") is not None:
            at, charge = now, r["charge_state"]
            self._charge[vin] = (at, charge)
            self._kept()
            self._gone.discard(vin)
            self._stale.discard(vin)
            self._behind.discard(vin)
        elif charge is not None and r.get("port_open") is not None:
            if r["port_open"] != (charge.get("charging_state") not in ("", "Disconnected")):
                self._behind.add(vin)
        if r.get("status"):
            self._status[vin] = (now, r["status"])
        for g, raw in (r.get("extras") or {}).items():
            self._extras.setdefault(vin, {})[g] = (int(now), raw)
            self._refused.get(vin, {}).pop(g, None)
        for g, reason in (r.get("refused") or {}).items():
            self._refused.setdefault(vin, {})[g] = (int(now), reason)
        state = dict(charge or {})
        if state:
            state["timestamp"] = int(at * 1000)
        if r.get("port_open") is False:
            state["charging_state"] = "Disconnected"  # a closed charge port: nothing's plugged in
        elif r.get("port_open") and state.get("charging_state") in (None, "", "Disconnected"):
            # Its port's open, though its charge wasn't read yet (or was read unplugged): it's plugged in.
            state["charging_state"] = "Stopped"
        if r.get("asleep") and state.get("charging_state") in ("Charging", "Starting"):
            state["charging_state"] = "Stopped"  # a car that's charging is awake: it's stopped since it was read
        last: dict[str, Any] = {
            "display_name": self.names.get(vin),
            "state": "asleep" if r.get("asleep") else "online",
            "vehicle_config": {"car_type": car_type(vin)},
            "charge_state": state,
        }
        status_at, status = self._status.get(vin, (0.0, None))
        found = details.from_ble(
            status,
            int(status_at) or None,
            charge,
            int(at) or None,
            self._extras.get(vin, {}),
            self._refused.get(vin, {}),
        )
        row = {"vin": vin, "last_state": last, "in_range": bool(r.get("heard")), "details": found,
               "linked": vin in self._linked}  # fmt: skip
        if r.get("woke") and why:
            row["woke"] = why
        if r.get("wake_failed"):
            row["wake_failed"] = int(self._no_wake.get(vin, now))  # until when it's left asleep
        return row

    def refresh_details(self, vin: str, wake: bool) -> dict[str, Any]:
        """Read everything about the car now: its charge and every group of details, waking it only with `wake`."""
        r = self.radio.read(vin, self.key, True, False, None, details.EXTRAS, wake)
        if not r.get("heard"):
            raise TeslaError("The car wasn't heard over Bluetooth. Check it's home and in range of the server.")
        if r.get("asleep") and not wake:
            raise CarAsleep(self._row(vin, r))  # what its security computer said still counts
        return self._row(vin, r)

    def command(self, vin: str, name: str, **params: Any) -> bool:
        if name not in COMMANDS or not VIN.match(vin):
            raise ValueError(f"Unknown command: {name}")
        ok = self.radio.command(vin, self.key, name, params)
        if ok:
            # What it was doing before isn't what it's doing now: read again at the next read. Until then, what was
            # read stands (so the page keeps showing it), with what the command set; its time stays the reading's.
            self._stale.add(vin)
            if vin in self._charge and name in TOOK:
                at, charge = self._charge[vin]
                field, param = TOOK[name]
                self._charge[vin] = (at, {**charge, field: params[param]})
                self._kept()
        return ok

    def _kept(self) -> None:
        """Keep each car's last charge reading (see __init__)."""
        if self.keep is not None:
            self.keep({vin: [at, charge] for vin, (at, charge) in self._charge.items()})


# -- the real radio ---------------------------------------------------------------------------------------------------


# The conversation under way: what it's doing ("reading its charge") and how strongly the car was heard (dBm), so a
# failure can say where it failed and whether the car's at the edge of range.
_TALK: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("tesla_talk")


def _step(text: str) -> None:
    if (t := _TALK.get(None)) is not None:
        t["step"] = text
        t["steps"].append((text, time.monotonic()))


def _timings(talk: dict[str, Any]) -> str:
    """How long each step of a conversation took: "listening for the car 1.2 s, connecting 3.4 s, …"."""
    marks = [*talk["steps"], ("", time.monotonic())]
    return ", ".join(f"{a} {b_t - a_t:.1f} s" for (a, a_t), (_, b_t) in itertools.pairwise(marks))


def signal(rssi: int | None) -> str:
    """How strongly the car was heard, in words: "strong (−64 dBm)"."""
    if rssi is None:
        return "unknown"
    word = "weak" if rssi < WEAK_RSSI else "fair" if rssi < FAIR_RSSI else "strong"
    return f"{word} ({rssi} dBm)".replace("-", "−")


def _where(talk: dict[str, Any] | None) -> str:
    """Where a conversation failed, and the car's signal, for its error: " while reading its charge. Its signal was
    weak (−91 dBm): …"."""
    if not talk:
        return "."
    out = f" while {talk['step']}." if talk.get("step") else "."
    rssi = talk.get("rssi")
    if rssi is not None:
        out += f" Its signal was {signal(rssi)}"
        out += (
            ". The server's Bluetooth adapter may be too far from the car (a USB extension lead helps)."
            if rssi < WEAK_RSSI
            else "."
        )
    return out


def _plain(said: str) -> str:
    """What Bluetooth said, without BlueZ's error name: "[org.bluez.Error.Failed] le-connection-abort-by-local" →
    "le-connection-abort-by-local"."""
    return re.sub(r"^\[org\.bluez[^]]*\]\s*", "", said.strip())[:120]


def _cause(e: BaseException, talk: dict[str, Any] | None = None) -> str:
    """What Bluetooth itself said, underneath tesla-fleet-api's error, for the error's end: " (Bluetooth said:
    le-connection-abort-by-local)"; "" when it said nothing. When connecting was tried more than once and the first
    try failed differently from the last (which is often only that the car's been forgotten since), both: the first
    is the one that says why."""
    said = ""
    seen: set[int] = set()
    while (e := e.__cause__ or e.__context__) is not None and id(e) not in seen:  # type: ignore[assignment]
        seen.add(id(e))
        if text := str(e).strip():
            said = _plain(text)
    tries = (talk or {}).get("tries") or []
    if tries and tries[0] not in said:
        return f" (Bluetooth said: {tries[0]}; then {said or tries[-1]})"
    return f" (Bluetooth said: {said})" if said else ""


def _explain(e: BaseException, talk: dict[str, Any] | None = None) -> TeslaError:
    """A TeslaError, in words, for whatever went wrong talking to the car (`talk`: where, and its signal)."""
    from bleak.exc import BleakError
    from tesla_fleet_api import exceptions as x

    def named(*names: str) -> bool:
        return any(isinstance(e, c) for n in names if isinstance(c := getattr(x, n, None), type))

    if isinstance(e, TeslaError):
        return e
    if named("NotOnWhitelistFault", "SignedMessageInformationFaultNotOnWhitelist", "SigningDisabled"):
        return TeslaError(
            "The car doesn't know this server's key. Pair it again (Manage → Integrations → Tesla).", refused=True
        )
    if named("WhitelistOperationLocalEntityAuthFailedTimedOutWaitingForTap"):
        return TeslaError("The key card wasn't tapped in time. Try again, sitting in the car with the card ready.")
    if named("WhitelistOperationLocalEntityAuthFailedUIDenied", "WhitelistOperationLocalEntityAuthFailedCancelled"):
        return TeslaError("Adding the key was declined on the car's screen.")
    if named("WhitelistOperationWhitelistFull", "WhitelistOperationKeychainWhileFSFull"):
        return TeslaError("The car has no room for another key. Remove one in the car (Controls → Locks), then retry.")
    if named("WhitelistOperationStatus"):
        return TeslaError(f"The car didn't add the key ({type(e).__name__.removeprefix('WhitelistOperation')}).")
    if named("TeslaFleetMessageFaultInsufficientPrivileges"):
        return TeslaError("The car won't let this server's key do that.")
    waking = str((talk or {}).get("step") or "").startswith("waking")
    if waking and (named("BluetoothTimeout", "BluetoothCommandFailed") or isinstance(e, TimeoutError)):
        return TeslaError(
            "The car is asleep and didn't wake up in time for the dashboard's key. It's tried again shortly. If it "
            "keeps happening with a charging-only key (which can't wake it), pair it again as a driver (Manage → "
            "Integrations → Tesla)."
        )
    if named("BluetoothTransportError") and _busy(talk):
        return TeslaError(BUSY_MESSAGE, busy=True)
    if named("BluetoothTransportError"):
        # Heard, but the link to it couldn't be made, or dropped: not range, when its signal was good.
        connecting = (talk or {}).get("step") == "connecting"
        what = "wouldn't take a Bluetooth connection" if connecting else "dropped the Bluetooth connection"
        return TeslaError(f"The car was heard, but {what} (tried {ATTEMPTS} times){_where(talk)}{_cause(e, talk)}")
    if named("BluetoothTimeout") or isinstance(e, TimeoutError):
        return TeslaError(f"The car didn't answer over Bluetooth in time{_where(talk)}")
    if named("TeslaFleetError"):
        return TeslaError(f"The car refused the request ({type(e).__name__}).")
    if isinstance(e, BleakError | OSError):
        return TeslaError(unavailable(e))
    return TeslaError(f"Bluetooth failed ({type(e).__name__}: {e}).")


def _busy(talk: dict[str, Any] | None) -> bool:
    """Whether the car was heard but offered no connection: connecting waited its full time (BUSY) at the first try.
    That's a car with all its connections taken (see the module's docstring), not a link that failed."""
    tries = (talk or {}).get("tries") or []
    return bool(tries) and tries[0] == BUSY and (talk or {}).get("step") == "connecting"


_LOOP: asyncio.AbstractEventLoop | None = None
_LOOP_LOCK = threading.Lock()
_HELD: dict[str, tuple[str, Any]] = {}  # vin -> (key, the car whose link is held open); touched only on the loop


def _loop() -> asyncio.AbstractEventLoop:
    """The event loop every conversation runs on, in a thread of its own, so a link held open outlives the
    conversation that made it."""
    global _LOOP
    with _LOOP_LOCK:
        if _LOOP is None or _LOOP.is_closed():
            loop = asyncio.new_event_loop()
            threading.Thread(target=loop.run_forever, name="tesla-bluetooth", daemon=True).start()
            _LOOP = loop
        return _LOOP


def _run(make: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    """`make()`, run on the loop and waited for here, in this thread's context (so _TALK is this conversation's)."""
    loop = _loop()
    ctx = contextvars.copy_context()
    done: concurrent.futures.Future[Any] = concurrent.futures.Future()

    def finish(t: asyncio.Task[Any]) -> None:
        if t.cancelled():
            done.cancel()
        elif (e := t.exception()) is not None:
            done.set_exception(e)
        else:
            done.set_result(t.result())

    def start() -> None:
        try:
            loop.create_task(make(), context=ctx).add_done_callback(finish)
        except BaseException as e:  # whatever it was, the caller gets it
            done.set_exception(e)

    loop.call_soon_threadsafe(start)
    return done.result()


def linked(vin: str) -> bool:
    """Whether a link to the car is held open now (as last known: the car may have let go since)."""
    return vin in _HELD


async def _hang_up(vin: str, car: Any) -> None:
    """Let go of a held link (or one that's dropped): what was read stands whether or not it goes cleanly."""
    _HELD.pop(vin, None)
    try:
        async with asyncio.timeout(HANG_UP_SECONDS):
            await car.disconnect()
    except Exception as e:  # the car's already gone, say
        log.info("Tesla over Bluetooth: disconnecting went wrong (%s: %s)", type(e).__name__, e)


async def _forget(path: str) -> None:
    """Have BlueZ forget the car (`path`, its D-Bus object: /org/bluez/hci0/dev_30_AF_…), as `bluetoothctl remove`
    does, after connecting to it failed. BlueZ keeps what it learned of a car: the services it last found on it
    (reused when connecting, rather than asked for again), and sometimes a connection it never let go of. After the
    car's changed (a software update while it was away, say), or a link that dropped half-made, connecting can then
    fail every time until it's forgotten: the car takes the connection and drops it as its services are looked up
    ("failed to discover services, device disconnected"), or connecting waits its full time. Forgotten, it's found
    afresh by the next conversation's scan. Only the server's own record goes: the car still knows the key, so
    nothing needs pairing again. Linux only (BlueZ); never raises."""
    from bleak_retry_connector import const

    if not const.IS_LINUX or not path.startswith("/org/bluez/") or "/dev_" not in path:
        return
    from bleak_retry_connector import close_stale_connections_by_address
    from bleak_retry_connector.bleak_manager import get_global_bluez_manager_with_timeout
    from dbus_fast.constants import MessageType
    from dbus_fast.message import Message

    address = path.rsplit("/dev_", 1)[1].replace("_", ":")
    try:
        async with asyncio.timeout(FORGET_SECONDS):
            await close_stale_connections_by_address(address)  # on any adapter
            manager = await get_global_bluez_manager_with_timeout()
            if (bus := getattr(manager, "_bus", None)) is None:
                log.info("Tesla over Bluetooth: couldn't forget the car (BlueZ not reached)")
                return
            reply = await bus.call(
                Message(
                    destination="org.bluez",
                    path=path.rsplit("/", 1)[0],
                    interface="org.bluez.Adapter1",
                    member="RemoveDevice",
                    signature="o",
                    body=[path],
                )
            )
        if reply is not None and reply.message_type == MessageType.ERROR:
            log.info("Tesla over Bluetooth: forgetting the car went wrong (%s)", reply.error_name)
        else:
            log.info("Tesla over Bluetooth: had BlueZ forget the car (%s), to find it afresh", address)
    except Exception as e:  # what went wrong connecting still stands
        log.info("Tesla over Bluetooth: forgetting the car went wrong (%s: %s)", type(e).__name__, e)


async def _talk(
    vin: str, key: str, then: Callable[[Any], Any], *, wake: bool, hold: Callable[[Any], bool] | None = None
) -> Any:
    """Find the car, connect, `await then(car)`, and disconnect. None when it isn't heard. With `hold`, the link is
    kept open after when `hold(what then gave)` says so (and what it gave, a dict, has `held`), and the next
    conversation talks over it without finding and connecting first; without `hold`, a held link is used and left
    held. A held link that's dropped (the car lets go of an idle one after a while) is made afresh.

    The scan runs until the conversation's over. BlueZ forgets a car it's only heard in passing as soon as scanning
    stops, unless the last broadcast it heard said it takes connections; a Tesla also sends ones that don't (its
    beacon), so with the scan stopped first, connecting could fail with the car "not found" however well it was heard."""
    from bleak import BleakScanner
    from cryptography.hazmat.primitives import serialization
    from tesla_fleet_api.tesla.bluetooth import TeslaBluetooth

    name = ble_name(vin)
    talk = _TALK.get(None)
    if (held := _HELD.get(vin)) is not None:
        hkey, car = held
        if hkey == key and car.client is not None and car.client.is_connected:
            _step("talking over the link held open")
            # As this conversation wants, not as the one that made the link did: a read that may not wake the car
            # mustn't leave a command after it unable to (a start for spare solar would fail while the car slept).
            car.wake_if_asleep = wake
            if talk is not None:
                talk["via"] = "held link"
            try:
                out = await then(car)
            except BaseException:  # dropped, or went wrong: the next conversation starts afresh
                await _hang_up(vin, car)
                raise
            if hold is None or hold(out):
                if isinstance(out, dict):
                    out["held"] = True
            else:
                await _hang_up(vin, car)
            return out
        await _hang_up(vin, car)  # the car's let go of it (or the key's changed): afresh
    heard: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

    def hear(device: Any, adv: Any) -> None:
        if (adv.local_name or device.name) != name or heard.done():
            return
        if talk is not None:
            talk["rssi"] = adv.rssi  # how strongly it was heard, for an error's sake
            details = device.details if isinstance(getattr(device, "details", None), dict) else {}
            adapter = str(details.get("path") or "").split("/")[3:4]
            kind = (details.get("props") or {}).get("AddressType")
            talk["via"] = ", ".join([*adapter, *([f"{kind} address"] if kind else [])])  # "hci0, public address"
            talk["path"] = details.get("path")  # BlueZ's record of it, to forget should connecting fail (_forget)
        heard.set_result(device)

    _step("listening for the car")
    scanner = BleakScanner(hear)
    await scanner.start()
    try:
        try:
            device = await asyncio.wait_for(heard, SCAN_SECONDS)
        except TimeoutError:
            return None
        _step("connecting")
        car = TeslaBluetooth().vehicles.create(
            vin,
            serialization.load_pem_private_key(key.encode(), None),  # type: ignore[arg-type]
            device,
            keepalive_interval=KEEPALIVE_SECONDS if hold is not None else None,  # else one conversation, then let go
            wake_if_asleep=wake,
        )
        car._default_timeout, car._actuation_timeout = REPLY_SECONDS, ACK_SECONDS
        car._wake_timeout = WAKE_SECONDS  # a command or read that wakes it waits this long for it
        with _connect_tries(talk):
            await car.connect()
        keep = False
        try:
            out = await then(car)
            keep = hold is not None and bool(hold(out))
            if keep and isinstance(out, dict):
                out["held"] = True
            return out
        finally:
            if keep:
                _HELD[vin] = (key, car)
            else:
                await _hang_up(vin, car)
    finally:
        try:
            await scanner.stop()
        except Exception as e:  # what was said still counts
            log.info("Tesla over Bluetooth: stopping the scan went wrong (%s: %s)", type(e).__name__, e)


# bleak-retry-connector's word for each try at connecting that failed (it only says so in its debug log): "Failed to
# connect: <why>, device_missing: …" or "Timed out trying to connect".
_TRY = re.compile(
    r"(Timed out) trying to connect|Failed to connect(?: due to services changes)?: (.*?)(?:, device_missing|, backing off| \(attempt|$)"
)


@contextlib.contextmanager
def _connect_tries(talk: dict[str, Any] | None) -> Iterator[None]:
    """While connecting, why each try failed, in `talk["tries"]`, and logged: bleak-retry-connector tries several
    times and its error is only the last try's, which after a first failure is often just that BlueZ has forgotten
    the car since. Its debug log isn't passed on (only what's INFO or above)."""
    if talk is None:
        yield
        return
    tries: list[str] = []
    talk["tries"] = tries
    seen = talk
    logger = logging.getLogger("bleak_retry_connector")

    class Tries(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.levelno >= logging.INFO:
                logging.getLogger().handle(record)
            elif m := _TRY.search(record.getMessage()):
                why = "timed out" if m.group(1) else _plain(m.group(2))
                tries.append(why)
                log.info("Tesla over Bluetooth: connecting failed (try %d, %s): %s", len(tries),
                         seen.get("via") or "adapter unknown", why)  # fmt: skip

    handler = Tries(logging.DEBUG)
    level, propagate = logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    try:
        yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
        logger.propagate = propagate


def _converse(coro: Callable[[], Any], sleep: Callable[[float], None] = time.sleep) -> Any:
    """Run one conversation in an event loop of its own, every failure turned into a TeslaError (which, unlike
    tesla-fleet-api's, pickles, for a Mac's process of its own). One whose link couldn't be made or dropped is had
    again from the start (ATTEMPTS)."""
    from tesla_fleet_api.exceptions import BluetoothTransportError

    for attempt in range(1, ATTEMPTS + 1):
        talk: dict[str, Any] = {"step": None, "rssi": None, "steps": []}
        token = _TALK.set(talk)
        start = time.monotonic()
        try:
            out = _run(coro)
            log.info("Tesla over Bluetooth: done in %.1f s (%s; signal %s)", time.monotonic() - start,
                     _timings(talk), signal(talk["rssi"]))  # fmt: skip
            return out
        except BaseException as e:  # tesla-fleet-api's errors are BaseExceptions
            if isinstance(e, KeyboardInterrupt | SystemExit):
                raise
            log.info("Tesla over Bluetooth: %s after %.1f s (%s; signal %s; %s)%s", type(e).__name__,
                     time.monotonic() - start, _timings(talk), signal(talk["rssi"]), talk.get("via") or "adapter unknown",
                     _cause(e, talk))  # fmt: skip
            path = talk.get("path")
            if isinstance(e, BluetoothTransportError) and talk["step"] == "connecting" and isinstance(path, str):
                # BlueZ's stale idea of the car can be why: forgotten, the next try (or read) finds it afresh.
                with contextlib.suppress(Exception):
                    _run(functools.partial(_forget, path))
            if isinstance(e, BluetoothTransportError) and attempt < ATTEMPTS and not _busy(talk):
                sleep(RETRY_PAUSE)  # (a busy car won't take the next try either: not had)
                continue
            raise _explain(e, talk) from None
        finally:
            _TALK.reset(token)
    raise AssertionError("unreachable")


CLOSURES = {"frontDriverDoor": "Driver door", "frontPassengerDoor": "Passenger door", "rearDriverDoor": "Rear left door",
            "rearPassengerDoor": "Rear right door", "frontTrunk": "Frunk", "rearTrunk": "Boot",
            "chargePort": "Charge port"}  # fmt: skip


def _status(status: Any) -> dict[str, Any]:
    """The security computer's status, in words (details' status group): locked, what's open, someone in it, gear."""
    from tesla_protocol.command import vcsec_pb2 as vc

    closures = status.closureStatuses if status.HasField("closureStatuses") else None
    shut = (vc.ClosureState_E.CLOSURESTATE_CLOSED, vc.ClosureState_E.CLOSURESTATE_UNKNOWN)
    presence = {vc.UserPresence_E.VEHICLE_USER_PRESENCE_PRESENT: True,
                vc.UserPresence_E.VEHICLE_USER_PRESENCE_NOT_PRESENT: False}  # fmt: skip
    gears = {vc.Gear_E.GEAR_PARK: "P", vc.Gear_E.GEAR_DRIVE: "D", vc.Gear_E.GEAR_REVERSE: "R",
             vc.Gear_E.GEAR_NEUTRAL: "N"}  # fmt: skip
    locked = (vc.VehicleLockState_E.VEHICLELOCKSTATE_LOCKED, vc.VehicleLockState_E.VEHICLELOCKSTATE_INTERNAL_LOCKED)
    return {
        "locked": status.vehicleLockState in locked,
        "open": [name for f, name in CLOSURES.items() if closures is not None and getattr(closures, f) not in shut],
        "user_present": presence.get(status.userPresence),
        "gear": gears.get(status.gear),
    }


async def _extras(car: Any, groups: tuple[str, ...]) -> tuple[dict[str, Any], dict[str, str]]:
    """The details groups asked for ({group: {field: message as a dict}}), and those the key may not read."""
    from google.protobuf.json_format import MessageToDict  # type: ignore[import-untyped]
    from tesla_fleet_api import exceptions as x
    from tesla_fleet_api.const import BluetoothVehicleData

    got: dict[str, Any] = {}
    refused: dict[str, str] = {}
    for g in groups:
        raw: dict[str, Any] = {}
        try:
            for request, field in READS[g]:
                data = await car.vehicle_data([getattr(BluetoothVehicleData, request)])
                raw[field] = MessageToDict(getattr(data, field), preserving_proto_field_name=True)
        except x.TeslaFleetMessageFaultInsufficientPrivileges:
            refused[g] = "The car doesn't share this with the dashboard's key (a charging manager)"
            continue
        except (x.BluetoothTransportError, x.BluetoothTimeout):
            break  # the connection's gone or the car's gone quiet: the rest wait for the next read
        except x.TeslaFleetError as e:
            log.info("Tesla %s: couldn't read its %s (%s)", car.vin[-6:], g, type(e).__name__)
            continue
        got[g] = raw
    return got, refused


def _read_now(
    vin: str,
    key: str,
    charge: bool,
    wake: bool,
    plugged: bool | None,
    extras: tuple[str, ...] = (),
    wake_for_extras: bool = False,
    hold: bool | None = None,
) -> dict[str, Any]:
    from google.protobuf.json_format import MessageToDict
    from tesla_fleet_api import exceptions as x
    from tesla_protocol.command.vcsec_pb2 import ClosureState_E, VehicleSleepStatus_E

    async def then(car: Any) -> dict[str, Any]:
        _step("asking whether it's asleep")
        status = await car.vehicle_state()  # the security computer: answers without waking the car
        asleep = status.vehicleSleepStatus == VehicleSleepStatus_E.VEHICLE_SLEEP_STATUS_ASLEEP
        port = status.closureStatuses.chargePort if status.HasField("closureStatuses") else None
        port_open = (
            None if port in (None, ClosureState_E.CLOSURESTATE_UNKNOWN) else port != ClosureState_E.CLOSURESTATE_CLOSED
        )
        out: dict[str, Any] = {"heard": True, "asleep": asleep, "port_open": port_open, "status": _status(status),
                               "charge_state": None, "extras": {}, "refused": {}}  # fmt: skip
        if asleep and wake_for_extras:  # asked for: a refresh the household said may wake it
            _step("waking it")
            await car.wake_up(wait=True, timeout=WAKE_SECONDS)
            asleep = out["asleep"] = False
            out["woke"] = True
        moved = port_open is not None and plugged is not None and port_open != plugged  # plugged in or out since
        read = charge or moved
        if asleep and wake and port_open is not False:
            # Woken first: reading its charge doesn't wake it (the library wakes a car only for a command), it only
            # waits out the asleep car's silence and fails.
            _step("waking it to read its charge")
            try:
                await car.wake_up(wait=True, timeout=WAKE_SECONDS)
            except x.BluetoothTransportError:
                raise  # the link dropped: had again from the start (_converse)
            except x.TeslaFleetError:
                out["wake_failed"] = True  # it didn't wake: what its security computer said still counts
                return out
            asleep = out["asleep"] = False
            out["woke"] = True
            read = True
        if not asleep and read:
            _step("reading its charge")
            cs = await car.charge_state()
            state = MessageToDict(cs, preserving_proto_field_name=True)
            state["charging_state"] = cs.charging_state.WhichOneof("type") or ""
            out["charge_state"] = state
        if extras and not asleep:
            _step("reading its details")
            out["extras"], out["refused"] = await _extras(car, extras)
        return out

    # Held only while it's plugged in (its port not closed): unplugged, it's let go to sleep in peace. Nor after a wake
    # that failed over it: the next try starts afresh, in case the link's the trouble.
    keep = (
        None
        if hold is None
        else (lambda out: bool(hold) and out.get("port_open") is not False and not out.get("wake_failed"))
    )
    return _converse(lambda: _talk(vin, key, then, wake=wake, hold=keep)) or {"heard": False}


STEPS = {"start_charging": "starting it charging", "stop_charging": "stopping its charging",
         "set_charging_amps": "setting its charging current", "set_charge_limit": "setting its charge limit"}  # fmt: skip


def _command_now(vin: str, key: str, name: str, params: dict[str, Any]) -> bool:
    from tesla_protocol.command.vcsec_pb2 import VehicleSleepStatus_E

    async def then(car: Any) -> bool:
        _step("asking whether it's asleep")
        status = await car.vehicle_state()
        asleep = status.vehicleSleepStatus == VehicleSleepStatus_E.VEHICLE_SLEEP_STATUS_ASLEEP
        _step("waking it first" if asleep else STEPS.get(name, "sending it a command"))
        if name == "start_charging":
            r = await car.charge_start()
        elif name == "stop_charging":
            r = await car.charge_stop()
        elif name == "set_charging_amps":
            r = await car.set_charging_amps(int(params["amps"]))
        else:
            r = await car.set_charge_limit(int(params["percent"]))
        return bool(((r or {}).get("response") or {}).get("result", True))

    out = _converse(lambda: _talk(vin, key, then, wake=True))
    if out is None:
        raise TeslaError("The car wasn't heard over Bluetooth. Check it's home and in range of the server.")
    return bool(out)


def _probe_now(vin: str, key: str) -> bool:
    from tesla_fleet_api import exceptions as x

    async def then(car: Any) -> bool:
        try:
            await car.vehicle_state()
        except (x.NotOnWhitelistFault, x.SignedMessageInformationFaultNotOnWhitelist):
            return False
        return True

    out = _converse(lambda: _talk(vin, key, then, wake=False))
    if out is None:
        raise TeslaError(
            "The car wasn't heard over Bluetooth. Check the VIN, and that the car is parked within range of the "
            "server (Bluetooth reaches about 10 m, less through walls)."
        )
    return bool(out)


def _pair_now(vin: str, key: str, seconds: float, role: str = "charging_manager") -> str | None:
    from tesla_fleet_api import exceptions as x
    from tesla_protocol.command.keys_pb2 import Role

    async def then(car: Any) -> dict[str, Any]:
        try:
            await car.pair(Role.ROLE_DRIVER if role == "driver" else Role.ROLE_CHARGING_MANAGER, timeout=seconds)
        except x.WhitelistOperationAttemptingToAddExistingKey:
            pass  # it has it already
        except x.BluetoothTimeout as e:  # neither the car's answer nor the key working came in time
            raise TeslaError(
                "The key card wasn't tapped in time. Try again, sitting in the car with the card ready."
            ) from e
        try:
            name = await car.query_display_name(max_attempts=2)
        except Exception:
            name = None
        return {"name": name}

    out = _converse(lambda: _talk(vin, key, then, wake=False))
    if out is None:
        raise TeslaError("The car went out of Bluetooth range. Try again closer to the server.")
    return out["name"]


class Bleak:
    """The real radio, one conversation at a time (app.core.bluetooth)."""

    def read(
        self,
        vin: str,
        key: str,
        charge: bool,
        wake: bool,
        plugged: bool | None,
        extras: tuple[str, ...] = (),
        wake_for_extras: bool = False,
        hold: bool | None = None,
    ) -> dict[str, Any]:
        return run_alone(_read_now, vin, key, charge, wake, plugged, extras, wake_for_extras, hold, refused=TeslaError)

    def command(self, vin: str, key: str, name: str, params: dict[str, Any]) -> bool:
        return run_alone(_command_now, vin, key, name, params, refused=TeslaError)

    def probe(self, vin: str, key: str) -> bool:
        return run_alone(_probe_now, vin, key, refused=TeslaError)

    def pair(self, vin: str, key: str, seconds: float, role: str = "charging_manager") -> str | None:
        return run_alone(_pair_now, vin, key, seconds, role, refused=TeslaError)
