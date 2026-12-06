"""Tesla through Tessie or over Bluetooth: the clients, reading a car's state, spare power, the charging decisions, and
the service that connects, follows the sun, and never fights the household, the same whichever way the car is
reached. Every request to Tessie, and the radio, is faked."""

from __future__ import annotations

import dataclasses
import io
import itertools
import json
import threading
import time
import urllib.error
from email.message import Message
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import Config
from app.core.database import Database
from app.features.car.service import CarService
from app.features.settings.store import SettingsStore
from app.features.tesla import bluetooth, control, details, history
from app.features.tesla.bluetooth import BluetoothClient, ble_name, car_type
from app.features.tesla.client import TeslaError
from app.features.tesla.control import Charger, Memory
from app.features.tesla.service import (
    LEVEL_ASLEEP,
    POLL_ACTIVE,
    POLL_AWAY,
    POLL_CHARGING,
    POLL_IDLE,
    TeslaService,
    TeslaSetupError,
    guess_model,
)
from app.features.tesla.tessie import TessieClient
from app.main import create_app

VIN = "7SAYGDEF1PA000001"
VIN2 = "7SAYGDEF1PA000002"
TOKEN = "tessie_0123456789abcdef"
HOME = (-27.47, 153.02)
THREE = Charger(phases=3, volts=230, min_amps=5, max_amps=16)  # 3.45 kW at 5 A, 690 W an amp


def last_state(**charge: Any) -> dict[str, Any]:
    cs = {
        "timestamp": 1_800_000_000_000,
        "charging_state": "Stopped",
        "battery_level": 50,
        "battery_range": 150,
        "charge_limit_soc": 80,
        "charge_current_request": 16,
        "charge_current_request_max": 16,
        "charger_actual_current": 0,
        "charger_voltage": 2,
        "fast_charger_present": False,
    } | charge
    return {
        "display_name": "Zappy",
        "state": "online",
        "vehicle_config": {"car_type": "modely", "trim_badging": "74d"},
        "drive_state": {"latitude": HOME[0], "longitude": HOME[1]},
        "charge_state": cs,
    }


def car(**charge: Any) -> control.CarState:
    return control.parse(VIN, last_state(**charge), HOME)


# -- the client ----------------------------------------------------------------------------------------


def test_the_client_sends_the_token_and_reads_the_cars() -> None:
    calls: list[tuple[Any, ...]] = []

    def request(method: str, url: str, body: Any, headers: dict[str, str], timeout: float) -> Any:
        calls.append((method, url, headers))
        if url.endswith("/vehicles"):
            return {"results": [{"vin": VIN, "last_state": {}}, {"vin": "not-a-vin"}]}
        return {"result": True}

    client = TessieClient(TOKEN, request)
    assert [v["vin"] for v in client.vehicles()] == [VIN]
    assert client.command(VIN, "set_charging_amps", amps=7) is True
    assert calls[0][2]["Authorization"] == f"Bearer {TOKEN}"
    assert calls[1][:2] == ("POST", f"https://api.tessie.com/{VIN}/command/set_charging_amps?amps=7")
    with pytest.raises(ValueError):
        client.command(VIN, "honk_horn")


def test_the_client_explains_a_refused_token() -> None:
    def request(*_: Any) -> Any:
        raise urllib.error.HTTPError("u", 401, "no", Message(), io.BytesIO(b""))

    with pytest.raises(TeslaError) as e:
        TessieClient(TOKEN, request).vehicles()
    assert e.value.refused and "access token" in str(e.value)


# -- the car's state and spare power --------------------------------------------------------------------


def test_a_cars_state_is_read_from_tessie() -> None:
    s = car(charging_state="Charging", charger_actual_current=10, charger_voltage=235)
    assert (s.plugged, s.charging, s.full, s.at_home) == (True, True, False, True)
    assert s.range_km == 241 and s.as_of == 1_800_000_000 and s.model == "modely"
    assert control.car_watts(s, THREE) == pytest.approx(10 * 235 * 3)
    assert not car(charging_state="Disconnected").plugged
    assert car(battery_level=80).full
    away = control.parse(VIN, last_state(), (-33.86, 151.21))
    assert away.at_home is False


def test_spare_power_with_the_home_battery_first() -> None:
    # Exporting 4 kW while the battery charges at its full 5 kW: 4 kW is spare.
    r = {"grid_power": -4000, "battery_power": -5000}
    assert control.spare_w(r, 0, first="battery", home_soc=60, battery_max_w=5000) == 4000
    # The car took 3.45 kW of it; the battery still gets its 5 kW: still 4 kW for the car.
    r = {"grid_power": -550, "battery_power": -5000}
    assert control.spare_w(r, 3450, first="battery", home_soc=60, battery_max_w=5000) == 4000
    # The battery charging at 2 kW when it could take 5: nothing for the car.
    r = {"grid_power": 0, "battery_power": -2000}
    assert control.spare_w(r, 0, first="battery", home_soc=60, battery_max_w=5000) == -3000
    # Full: what would be exported is the car's.
    r = {"grid_power": -2500, "battery_power": 0}
    assert control.spare_w(r, 0, first="battery", home_soc=99, battery_max_w=5000) == 2500


def test_spare_power_with_the_car_first() -> None:
    # What the battery is charging with is the car's too; what it gives isn't.
    assert control.spare_w({"grid_power": -500, "battery_power": -3000}, 0, first="car", home_soc=40,
                           battery_max_w=5000) == 3500  # fmt: skip
    assert control.spare_w({"grid_power": 0, "battery_power": 1200}, 3450, first="car", home_soc=40,
                           battery_max_w=5000) == 2250  # fmt: skip
    assert control.spare_w({"battery_power": 0}, 0, first="car", home_soc=40, battery_max_w=0) is None


# -- deciding ----------------------------------------------------------------------------------------------


def test_it_starts_only_after_spare_power_has_lasted() -> None:
    mem, s = Memory(), car()
    assert control.decide("solar", s, THREE, 4200, 300, mem, 1000) is None
    assert control.decide("solar", s, THREE, 4200, 300, mem, 1000 + control.START_AFTER - 1) is None
    d = control.decide("solar", s, THREE, 4200, 300, mem, 1000 + control.START_AFTER)
    assert d is not None and (d.action, d.amps) == ("start", 6)  # 4200 / 690 = 6 A


def test_each_car_can_time_its_own_charging() -> None:
    # Started after a minute rather than three, and switched again after a minute rather than five.
    quick = control.Timing(start_after=60, min_switch=60, stop_after=60, amps_every=10)
    mem, s = Memory(), car()
    assert control.decide("solar", s, THREE, 4200, 300, mem, 1000, quick) is None
    d = control.decide("solar", s, THREE, 4200, 300, mem, 1060, quick)
    assert d is not None and d.action == "start"
    # Charging: the current changes after ten seconds, and it's stopped a minute after it's gone short.
    mem = Memory(command="start", command_at=0, amps=6, amps_at=1000)
    on = car(charging_state="Charging", charge_current_request=6, charger_actual_current=6)
    d = control.decide("solar", on, THREE, 9000, 300, mem, 1010, quick)
    assert d is not None and (d.action, d.amps) == ("amps", 13)
    mem.amps, mem.amps_at = 5, 1010  # at its lowest
    assert control.decide("solar", on, THREE, 2000, 300, mem, 1100, quick) is None
    d = control.decide("solar", on, THREE, 2000, 300, mem, 1160, quick)
    assert d is not None and d.action == "stop"
    # With the home battery first, it counts as full from where it's set.
    r = {"grid_power": -2500, "battery_power": 0}
    assert control.spare_w(r, 0, first="battery", home_soc=92, battery_max_w=5000) == -2500
    assert control.spare_w(r, 0, first="battery", home_soc=92, battery_max_w=5000, battery_full=90) == 2500
    # Made ready an hour ahead rather than half an hour.
    plugged = car(charging_state="Stopped")
    assert control.readiness(plugged, "solar", False, 1000 + 3600, None, 3450, 1000) == "quiet"
    assert control.readiness(plugged, "solar", False, 1000 + 3600, None, 3450, 1000, lead=3600) == "ready"


def test_timings_are_checked_and_go_back_to_their_defaults() -> None:
    cfg = control.clean({"start_after": 60, "average": 300})
    assert control.Timing.of(cfg) == control.Timing(start_after=60, average=300)
    assert control.Timing.of(control.clean({"start_after": None}, cfg)) == control.Timing(average=300)
    for key, bad in (("start_after", -1), ("start_after", 1801), ("min_switch", 30), ("battery_full", 101),
                     ("amps_every", "60"), ("lead", True)):  # fmt: skip
        with pytest.raises(ValueError):
            control.clean({key: bad})


def test_the_outlook_says_what_is_next_and_when() -> None:
    now = 1_000_000
    t = control.Timing()  # 3 min of steady sun to start, 5 short to stop, 5 between the two, a minute between speeds
    # Not charging: nothing known yet; then short of the 3.45 kW it takes to start at 5 A on three phases.
    assert control.outlook(car(), THREE, None, 300, Memory(), now)["state"] == "measuring"
    o = control.outlook(car(), THREE, 2000, 300, Memory(), now)
    assert (o["next"], o["state"], o["need_w"], o["start_w"]) == ("start", "short", 1450, 3450)
    # Enough for a minute: it starts in two more, at 7 A.
    o = control.outlook(car(), THREE, 5000, 300, Memory(enough_since=now - 60), now, t)
    assert (o["state"], o["since"], o["at"], o["wait"], o["amps"]) == ("counting", now - 60, now + 120, "steady", 7)
    # Stopped 100 s ago: the least time between stopping and starting again is what it waits on.
    mem = Memory(command="stop", command_at=now - 100, enough_since=now - 200)
    o = control.outlook(car(), THREE, 5000, 300, mem, now, t)
    assert (o["at"], o["wait"]) == (now + 200, "switch")
    # Charging and short (even borrowing 300 W) for a minute: it stops in four more, unless the sun picks up.
    charging = car(charging_state="Charging", charge_current_request=7)
    mem = Memory(command="start", command_at=now - 3600, amps=7, short_since=now - 60)
    o = control.outlook(charging, THREE, 2000, 300, mem, now, t)
    assert (o["next"], o["state"], o["at"], o["floor_w"]) == ("stop", "stopping", now + 240, 3150)
    # Charging with more sun: up to 11 A, the change due a minute after the last.
    mem = Memory(command="start", command_at=now - 3600, amps=7, amps_at=now - 10)
    o = control.outlook(charging, THREE, 8000, 300, mem, now, t)
    assert (o["next"], o["state"], o["target"], o["at"]) == ("amps", "following", 11, now + 50)
    assert control.outlook(charging, THREE, 4830, 300, mem, now, t)["at"] is None  # already at 7 A
    assert control.outlook(car(battery_level=80), THREE, 5000, 300, Memory(), now) is None  # full


def test_the_current_follows_whatever_is_spare() -> None:
    # On one phase at 240 V each amp is 240 W: 1.5 kW charges at 6 A, 2.6 kW at 10 A, 4.1 kW at 17 A, and so on.
    one = Charger(phases=1, volts=240, min_amps=5, max_amps=32)
    mem = Memory(command="start", command_at=0, amps=5, amps_at=0)
    s = car(charging_state="Charging", charge_current_request=5, charge_current_request_max=32)
    for spare, amps in ((1500, 6), (2600, 10), (4100, 17), (9000, 32)):
        d = control.decide("solar", s, one, spare, 0, mem, 10_000 + amps * 100)
        assert d is not None and d.amps == amps
        mem.amps, mem.amps_at = amps, 10_000 + amps * 100
    # On three phases each amp is 690 W: 1.5 kW isn't enough for 5 A (3.45 kW) at all.
    assert control.decide("solar", car(), THREE, 1500, 0, Memory(), 10**6) is None


def test_the_supply_is_measured_from_the_car() -> None:
    # 5 A at 241 V drawing 1 kW (Tesla rounds to whole kW): one phase. At 3 kW+: three.
    one = car(charging_state="Charging", charger_actual_current=5, charger_voltage=241, charger_power=1)
    three = car(charging_state="Charging", charger_actual_current=6, charger_voltage=238, charger_power=4)
    assert control.measured(one) == (1, 241)
    assert control.measured(three) == (3, 238)
    assert control.measured(car()) == (None, None)
    # On one phase at 240 V, 1.2 kW spare is enough for 5 A.
    assert Charger(phases=1, volts=240, min_amps=5, max_amps=32).amps_for(1200) == 5


def test_a_dip_resets_the_wait_to_start() -> None:
    mem, s = Memory(), car()
    control.decide("solar", s, THREE, 4200, 300, mem, 1000)
    control.decide("solar", s, THREE, 2000, 300, mem, 1100)
    assert control.decide("solar", s, THREE, 4200, 300, mem, 1200) is None
    assert control.decide("solar", s, THREE, 4200, 300, mem, 1200 + control.START_AFTER) is not None


def test_charging_follows_the_sun_and_stops_when_its_short() -> None:
    mem = Memory(command="start", command_at=0, amps=6, amps_at=0)
    s = car(charging_state="Charging", charge_current_request=6, charger_actual_current=6)
    d = control.decide("solar", s, THREE, 9000, 300, mem, 1000)
    assert d is not None and (d.action, d.amps) == ("amps", 13)
    mem.amps, mem.amps_at = 13, 1000
    # Within its allowance (3.2 kW + 300 W covers 5 A): it keeps going at its lowest.
    d = control.decide("solar", s, THREE, 3200, 300, mem, 1100)
    assert d is not None and (d.action, d.amps) == ("amps", 5)
    mem.amps, mem.amps_at = 5, 1100
    # Short by more than that: it stops once it's been short a while.
    assert control.decide("solar", s, THREE, 2000, 300, mem, 1200) is None
    d = control.decide("solar", s, THREE, 2000, 300, mem, 1200 + control.STOP_AFTER)
    assert d is not None and d.action == "stop"


def test_a_car_that_starts_on_plugging_in_is_stopped_without_spare_solar() -> None:
    s = car(charging_state="Charging", charger_actual_current=16)
    d = control.decide("solar", s, THREE, 200, 300, Memory(), 1000)
    assert d is not None and d.action == "stop"


def test_a_full_car_is_left_alone() -> None:
    assert control.decide("solar", car(battery_level=80), THREE, 9000, 0, Memory(), 10**6) is None


def test_the_household_taking_over_is_noticed() -> None:
    mem = Memory(command="stop", command_at=1000)
    charging = car(charging_state="Charging", timestamp=1_500_000)
    assert control.taken_over(charging, mem, 1000 + control.GRACE - 1) is None
    assert "started outside" in (control.taken_over(charging, mem, 1000 + control.GRACE) or "")
    mem = Memory(command="start", command_at=1000, amps=8, amps_at=1000)
    # Taken but never begun (the car still waking, say): not the household's doing, so it's started again.
    assert control.taken_over(car(timestamp=1_900_000), mem, 2000) is None
    mem.charged = True
    assert "stopped outside" in (control.taken_over(car(timestamp=1_900_000), mem, 2000) or "")
    changed = car(charging_state="Charging", charge_current_request=12, timestamp=1_900_000)
    assert "to 12 A" in (control.taken_over(changed, mem, 2000) or "")
    assert control.taken_over(car(charging_state="Complete", battery_level=80, timestamp=1_900_000), mem, 2000) is None
    # What Tessie has from before the command says nothing about it.
    assert control.taken_over(car(timestamp=500), mem, 2000) is None


def test_settings_are_checked() -> None:
    assert control.clean({"mode": "solar"})["mode"] == "solar"
    for bad in ({"mode": "turbo"}, {"grid_w": -1}, {"grid_w": True}, {"first": "yes"}):
        with pytest.raises(ValueError):
            control.clean(bad)


def test_the_model_year_is_read_from_the_vin() -> None:
    assert control.model_year("7SAYGDEF2NF000001") == 2022  # N
    assert control.model_year("5YJ3E1EA1JF000001") == 2018  # J
    assert control.model_year("7SAYGDEF1TA000001") == 2026  # T
    assert control.model_year("nope") is None


def test_the_paint_is_read_from_what_tesla_calls_it() -> None:
    assert control.paint({"vehicle_config": {"exterior_color": "MidnightSilver"}}) == "#50555c"
    assert control.paint({"vehicle_config": {"exterior_color": "Pearl White"}}) == "#ecebe6"
    assert control.paint({"vehicle_config": {"exterior_color": "Lilac"}}) is None  # one it doesn't know
    assert control.paint({"vehicle_config": {"car_type": "modely"}}) is None  # over Bluetooth: not given


def test_settings_kept_before_sharing_carry_on() -> None:
    assert control.clean({}, {"mode": "solar", "battery_first": False, "grid_w": 300}) == {
        "mode": "solar", "first": "car", "grid_w": 300}  # fmt: skip
    assert control.clean({}, {"battery_first": True})["first"] == "battery"
    assert control.clean({"first": "shared"}, {"battery_first": True})["first"] == "shared"


def test_models_are_guessed_from_teslas_names() -> None:
    assert guess_model("modely", "74d") == "tesla-model-y-lr"
    assert guess_model("model3", "p74d") == "tesla-model-3-perf"
    assert guess_model("modely", "50") == "tesla-model-y-rwd"
    assert guess_model("models", "100d") is None


# -- Bluetooth -----------------------------------------------------------------------------------------------


def test_a_car_is_found_by_the_name_its_vin_makes() -> None:
    assert ble_name(VIN) == "S" + __import__("hashlib").sha1(VIN.encode()).hexdigest()[:16] + "C"
    assert car_type("7SAYGDEF1PA000001") == "modely" and car_type("5YJ3E1EA7KF000001") == "model3"


class ScriptedRadio:
    """Answers each read as told, and records what was asked."""

    def __init__(self, *answers: dict[str, Any]) -> None:
        self.answers = list(answers)
        self.asked: list[tuple[bool, bool, bool | None]] = []
        self.holds: list[bool | None] = []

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
        self.asked.append((charge, wake, plugged))
        self.holds.append(hold)
        return self.answers.pop(0)

    def command(self, vin: str, key: str, name: str, params: dict[str, Any]) -> bool:
        return True


def test_bluetooth_keeps_the_last_charge_while_the_car_sleeps() -> None:
    clock = Clock()
    charge = last_state(charging_state="Stopped", battery_level=61)["charge_state"]
    radio = ScriptedRadio(
        {"heard": True, "asleep": False, "port_open": True, "charge_state": charge},
        {"heard": True, "asleep": True, "port_open": True, "charge_state": None},
        {"heard": True, "asleep": True, "port_open": False, "charge_state": None},
        {"heard": False},
    )
    client = BluetoothClient("key", lambda: [VIN], radio, clock)  # type: ignore[arg-type]
    [awake] = client.vehicles()
    assert awake["in_range"] and awake["last_state"]["charge_state"]["battery_level"] == 61
    assert radio.asked[0] == (True, True, None)  # nothing read yet: read it, waking it if it must
    clock.t += 60
    asleep = client.vehicles()[0]["last_state"]
    assert asleep["state"] == "asleep" and asleep["charge_state"]["charging_state"] == "Stopped"
    assert asleep["charge_state"]["timestamp"] == 1_800_000_000_000  # when it was read, not now
    assert radio.asked[1] == (False, False, True)  # quiet, and read lately: not again, and never woken for it
    clock.t += 60
    closed = client.vehicles()[0]
    assert closed["last_state"]["charge_state"]["charging_state"] == "Disconnected"  # the port's shut
    away = control.parse(VIN, client.vehicles()[0]["last_state"], HOME, in_range=False)
    assert away.at_home is False and away.in_range is False


def test_bluetooth_reads_a_car_back_in_range_at_once() -> None:
    clock = Clock()
    charge = last_state(charging_state="Disconnected")["charge_state"]
    awake = {"heard": True, "asleep": False, "port_open": False, "charge_state": charge}
    radio = ScriptedRadio(awake, {"heard": False}, awake)
    client = BluetoothClient("key", lambda: [VIN], radio, clock)  # type: ignore[arg-type]
    client.vehicles({VIN: "quiet"})
    clock.t += 600
    client.vehicles({VIN: "quiet"})  # gone
    clock.t += 600
    client.vehicles({VIN: "quiet"})  # back, ten minutes later: read now, not in an hour
    assert radio.asked[2][0] is True


def test_bluetooth_leaves_a_car_it_is_told_to_skip_alone() -> None:
    radio = ScriptedRadio({"heard": False})
    client = BluetoothClient("key", lambda: [VIN, VIN2], radio, Clock())  # type: ignore[arg-type]
    rows = client.vehicles({VIN: "night", VIN2: "skip"})
    assert [r["vin"] for r in rows] == [VIN] and len(radio.asked) == 1


def test_bluetooth_reads_as_closely_as_the_car_is_followed() -> None:
    clock = Clock()
    charge = last_state(charging_state="Disconnected")["charge_state"]
    awake = {"heard": True, "asleep": False, "port_open": False, "charge_state": charge}
    radio = ScriptedRadio(*[awake] * 5)
    client = BluetoothClient("key", lambda: [VIN], radio, clock)  # type: ignore[arg-type]
    client.vehicles()
    clock.t += 60
    client.vehicles({VIN: "quiet"})
    clock.t += control.QUIET_READ
    client.vehicles({VIN: "quiet"})  # an hour on: its charge, if it's awake, but it isn't woken for it
    client.vehicles({VIN: "ready"})  # read every time, and woken if it sleeps
    client.vehicles({VIN: "active"})
    assert radio.asked == [
        (True, True, None),
        (False, False, False),
        (True, False, False),
        (True, True, False),
        (True, False, False),
    ]


# -- the service, through each way of reaching the car ----------------------------------------------------------


class FakeTessie:
    def __init__(self) -> None:
        self.state = last_state()
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self.fail: TeslaError | None = None
        self.clock: Clock | None = None  # stamps each reading with the time, as Tessie does
        self.refreshed: list[bool] = []

    def charge(self, **kw: Any) -> None:
        self.state["charge_state"].update(kw)

    def vehicles(self, want: dict[str, str] | None = None) -> list[dict[str, Any]]:
        if self.fail:
            raise self.fail
        if self.clock:
            self.state["charge_state"]["timestamp"] = int(self.clock() * 1000)
        last = json.loads(json.dumps(self.state))
        return [{"vin": VIN, "last_state": last, "details": details.from_fleet(last)}]

    def refresh_details(self, vin: str, wake: bool) -> dict[str, Any]:
        from app.features.tesla.client import CarAsleep

        self.refreshed.append(wake)
        row = self.vehicles()[0] | {"vin": vin}
        row["details"] = details.from_fleet(row["last_state"])
        if self.state.get("state") == "asleep" and not wake:
            raise CarAsleep(row)
        return row

    def command(self, vin: str, name: str, **params: Any) -> bool:
        self.commands.append((name, params))
        if name == "start_charging":
            self.charge(charging_state="Charging")
        elif name == "stop_charging":
            self.charge(charging_state="Stopped")
        elif name == "set_charging_amps":
            self.charge(charge_current_request=params["amps"])
        cs = self.state["charge_state"]
        on = cs["charging_state"] == "Charging"
        self.charge(charger_actual_current=cs["charge_current_request"] if on else 0, charger_voltage=230 if on else 2)
        return True


# Each group of details as the car gives it over Bluetooth (MessageToDict's shapes).
BLE_EXTRAS: dict[str, dict[str, Any]] = {
    "schedule": {"charge_schedule_state": {"charge_schedules": [
        {"name": "Nights", "days_of_week": 0b0111110, "start_enabled": True, "start_time": 1320, "enabled": True}
    ]}},
    "climate": {"climate_state": {"inside_temp_celsius": 41.0, "outside_temp_celsius": 30.5, "is_climate_on": False,
                                  "climate_keeper_mode": {"Off": {}},
                                  "cabin_overheat_protection": "CabinOverheatProtectionOn"}},
    "security": {"closures_state": {"sentry_mode_state": {"Armed": {}}, "window_open_driver_rear": True}},
    "tyres": {"tire_pressure_state": {"tpms_pressure_fl": 2.9, "tpms_pressure_rr": 2.4, "tpms_soft_warning_rr": True}},
    "driving": {"drive_state": {"odometer_in_hundredths_of_a_mile": 1_000_000, "shift_state": {"P": {}}}},
    "software": {"software_update_state": {"status": {"Downloading": {}}, "version": "2026.38.1", "download_perc": 40},
                 "legacy_vehicle_state": {"car_version": "2026.32.6 abc"}},
    "media": {"media_state": {"media_playback_status": "Stopped"}},
}  # fmt: skip


class FakeRadio:
    """The same car, over Bluetooth: heard while it's at home (where its location says it is)."""

    def __init__(self, car: FakeTessie) -> None:
        self.car = car
        self.keys: set[str] = set()
        self.taps = 0
        self.fail: TeslaError | None = None
        self.asleep = False  # it stays so until it's woken, or a command wakes it
        self.wakes = True  # whether the key can wake it (a charging manager's may not)
        self.roles: dict[str, str] = {}  # key -> its role in the car
        self.tap_fails: TeslaError | None = None
        self.asked: list[tuple[bool, bool]] = []
        self.extras_asked: list[tuple[str, ...]] = []
        self.refuse: set[str] = set()  # groups the key may not read
        self.holds: list[bool | None] = []  # whether each read asked for the link to be held open after

    def _home(self) -> bool:
        ds = self.car.state.get("drive_state") or {}
        return control.distance_m((ds["latitude"], ds["longitude"]), HOME) < 500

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
        self.asked.append((charge, wake))
        self.extras_asked.append(extras)
        self.holds.append(hold)
        if self.fail:
            raise self.fail
        if not self._home():
            return {"heard": False}
        if key not in self.keys:
            raise TeslaError("The car doesn't know this server's key.", refused=True)
        cs = json.loads(json.dumps(self.car.state["charge_state"]))
        port = cs["charging_state"] != "Disconnected"
        status = {"locked": True, "open": ["Charge port"] if port else [], "user_present": False, "gear": "P"}
        if self.asleep and wake and port and not self.wakes:  # it was asked to wake, and didn't
            return {"heard": True, "asleep": True, "port_open": port, "status": status, "charge_state": None,
                    "wake_failed": True}  # fmt: skip
        woke = self.asleep and ((wake and port) or wake_for_extras)
        if woke:
            self.asleep = False
        if self.asleep:
            return {"heard": True, "asleep": True, "port_open": port, "status": status, "charge_state": None}
        got = {g: BLE_EXTRAS[g] for g in extras if g not in self.refuse}
        refused = {g: "Not for this key" for g in extras if g in self.refuse}
        return {"heard": True, "asleep": False, "port_open": port, "status": status, "charge_state": cs,
                "extras": got, "refused": refused, "woke": woke}  # fmt: skip

    def command(self, vin: str, key: str, name: str, params: dict[str, Any]) -> bool:
        self.asleep = False
        return self.car.command(vin, name, **params)

    def probe(self, vin: str, key: str) -> bool:
        if self.fail:
            raise self.fail
        return key in self.keys

    def pair(self, vin: str, key: str, seconds: float, role: str = "charging_manager") -> str | None:
        if self.tap_fails:
            raise self.tap_fails
        self.taps += 1
        self.keys.add(key)
        self.roles[key] = role
        return "Zappy"


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t


class FakeLive:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.latest: dict[str, Any] | None = None
        self.ev: Any = None

    def reading(self, grid: float, battery: float = 0, soc: float = 100) -> None:
        self.latest = {"ts": int(self.clock()), "grid_power": grid, "battery_power": battery, "battery_soc": soc}

    def battery_kwh(self) -> float:
        return 10.0

    def reserve(self) -> float:
        return 10.0

    def publish(self) -> None:
        pass


@pytest.fixture
def tessie() -> FakeTessie:
    return FakeTessie()


@pytest.fixture
def radio(tessie: FakeTessie) -> FakeRadio:
    return FakeRadio(tessie)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def live(clock: Clock) -> FakeLive:
    return FakeLive(clock)


@pytest.fixture(params=["tessie", "bluetooth"])
def provider(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def svc(
    db: Database, config: Config, tessie: FakeTessie, radio: FakeRadio, live: FakeLive, clock: Clock
) -> TeslaService:
    tessie.clock = clock
    settings = SettingsStore(db, config)
    settings.load()
    settings.save({"latitude": HOME[0], "longitude": HOME[1]})
    return TeslaService(
        config, db, live, CarService(db), settings,  # type: ignore[arg-type]
        tessie=lambda _: tessie, radio=radio, clock=clock, spawn=lambda fn: fn(),  # type: ignore[arg-type]
    )  # fmt: skip


def connect(svc: TeslaService, provider: str) -> dict[str, Any]:
    """Connect the car through Tessie, or pair it over Bluetooth (the pairing runs at once here)."""
    if provider == "tessie":
        return svc.connect(TOKEN)
    svc.pair(VIN.lower())
    status = svc.status()
    assert status["bluetooth"]["pairing"]["step"] == "done", status["bluetooth"]["pairing"]
    return status


def svc_car(svc: TeslaService) -> dict[str, Any]:
    """What the (fake) car is really doing."""
    fake: FakeTessie = svc._tessie("")  # type: ignore[assignment]
    cs: dict[str, Any] = fake.state["charge_state"]
    return cs


def minutes(
    svc: TeslaService, live: FakeLive, clock: Clock, n: int, grid: float | None = None, spare: float | None = None
) -> None:
    """Run the loop for `n` minutes with a new inverter reading each minute: the grid's power as given, or from
    what's `spare` less what the car draws."""
    for _ in range(n):
        clock.t += 60
        if spare is not None:
            cs = svc_car(svc)
            draw = cs.get("charge_current_request", 0) * 230 * 3 if cs.get("charging_state") == "Charging" else 0
            grid = draw - spare
        assert grid is not None
        live.reading(grid)
        svc.tick()


def test_connecting_ties_the_tesla_to_a_new_car(svc: TeslaService, provider: str) -> None:
    status = connect(svc, provider)
    assert status["connected"] and status["provider"] == provider
    [v] = status["vehicles"]
    details = svc.cars.view(v["car"])
    # Tessie says it's a dual-motor Model Y; over Bluetooth only the VIN says what it is.
    model = "tesla-model-y-lr" if provider == "tessie" else "tesla-model-y-rwd"
    assert details["name"] == "Zappy" and details["model"]["id"] == model
    assert v["control"]["mode"] == "solar"  # a new car charges from spare sun unless its owner chose otherwise
    # Connecting again keeps the same car.
    assert connect(svc, provider)["vehicles"][0]["car"] == v["car"]


def test_the_token_and_key_only_show_masked(svc: TeslaService, provider: str) -> None:
    status = connect(svc, provider)
    if provider == "tessie":
        assert status["token"] == "tess…cdef"
    else:
        assert status["token"] is None and len(status["bluetooth"]["key"]) == 8
        assert "PRIVATE" not in json.dumps(status)


def test_a_bad_token_isnt_kept(svc: TeslaService, tessie: FakeTessie) -> None:
    tessie.fail = TeslaError("Tessie didn't accept the access token.", 401)
    with pytest.raises(TeslaSetupError) as e:
        svc.connect(TOKEN)
    assert e.value.status == 400 and not svc.connected
    with pytest.raises(TeslaSetupError):
        svc.connect("x")


def test_pairing_takes_a_tap_once(svc: TeslaService, radio: FakeRadio) -> None:
    with pytest.raises(TeslaSetupError):
        svc.pair("not a vin")
    connect(svc, "bluetooth")
    assert radio.taps == 1
    svc.disconnect()
    connect(svc, "bluetooth")  # the car still has the key: no tap
    assert radio.taps == 1


def test_the_key_can_be_paired_again_as_a_driver_to_wake_the_car(svc: TeslaService, radio: FakeRadio) -> None:
    connect(svc, "bluetooth")
    first = svc._key()
    assert svc.status()["bluetooth"]["role"] == "charging_manager" and radio.roles[first] == "charging_manager"
    # Another role takes a new key: until the card's tapped, the old one is the one used.
    radio.tap_fails = TeslaError("The key card wasn't tapped in time.")
    svc.pair(VIN, "driver")
    assert svc.status()["bluetooth"]["pairing"]["step"] == "failed" and svc._key() == first
    radio.tap_fails = None
    svc.pair(VIN, "driver")
    status = svc.status()
    assert status["bluetooth"]["pairing"]["step"] == "done" and status["bluetooth"]["role"] == "driver"
    assert svc._key() != first and radio.roles[svc._key()] == "driver" and radio.taps == 2
    assert "as a driver" in svc.log()[0]["text"]
    # Pairing again in the same role needs no tap: the car knows the key.
    svc.pair(VIN)
    assert radio.taps == 2 and svc.status()["bluetooth"]["role"] == "driver"
    with pytest.raises(TeslaSetupError):
        svc.pair(VIN, "owner")


def test_a_key_kept_before_there_was_a_choice_is_a_charging_manager(svc: TeslaService) -> None:
    svc._put("tesla_key", {"pem": bluetooth.new_key(), "made_at": 1})
    assert svc.status()["bluetooth"]["role"] == "charging_manager"


def test_a_failed_pairing_says_why(svc: TeslaService, radio: FakeRadio) -> None:
    radio.fail = TeslaError("The car wasn't heard over Bluetooth.")
    status = svc.pair(VIN)
    assert status["bluetooth"]["pairing"]["step"] == "failed"
    assert "wasn't heard" in svc.status()["bluetooth"]["pairing"]["error"] and not svc.connected


def test_switching_keeps_each_cars_settings(svc: TeslaService, radio: FakeRadio, live: FakeLive,
                                            clock: Clock) -> None:  # fmt: skip
    car_id = connect(svc, "tessie")["vehicles"][0]["car"]
    svc.configure(VIN, {"mode": "solar", "grid_w": 800})
    status = connect(svc, "bluetooth")
    [v] = status["vehicles"]
    assert status["provider"] == "bluetooth" and status["token"] is None
    assert (v["car"], v["control"]["mode"], v["control"]["grid_w"]) == (car_id, "solar", 800)
    minutes(svc, live, clock, 1, grid=0)
    assert svc.status()["vehicles"][0]["state"]["in_range"] is True
    # And back again.
    assert connect(svc, "tessie")["vehicles"][0]["control"]["mode"] == "solar"


def test_off_never_commands_but_records_the_level(svc: TeslaService, provider: str, tessie: FakeTessie,
                                                  live: FakeLive, clock: Clock) -> None:  # fmt: skip
    car_id = connect(svc, provider)["vehicles"][0]["car"]
    svc.configure(VIN, {"mode": "off"})
    minutes(svc, live, clock, 10, grid=-8000)
    assert tessie.commands == []
    level = svc.cars.level(car_id, int(clock()))
    assert level is not None and level["given"] == 50


def test_solar_mode_starts_follows_and_stops(svc: TeslaService, provider: str, tessie: FakeTessie, live: FakeLive,
                                             clock: Clock) -> None:  # fmt: skip
    connect(svc, provider)
    svc.cars.update(svc.status()["vehicles"][0]["car"], {"car_phases": 3, "car_min_amps": 5, "car_amps": 16})
    svc.configure(VIN, {"mode": "solar"})
    minutes(svc, live, clock, 1, spare=5000)
    # The page is told it's counting down to starting, and when.
    o = svc.status()["vehicles"][0]["outlook"]
    assert (o["next"], o["state"], o["amps"]) == ("start", "counting", 7) and o["at"] > clock.t
    minutes(svc, live, clock, 4, spare=5000)
    assert tessie.commands[:2] == [("set_charging_amps", {"amps": 7}), ("start_charging", {})]  # 5 kW / 690 W
    assert svc.status()["vehicles"][0]["outlook"]["state"] == "following"
    # More sun: taken up to 11 A (8 kW), an amp change a minute at most, settling there.
    minutes(svc, live, clock, 6, spare=8000)
    assert tessie.commands[-1] == ("set_charging_amps", {"amps": 11})
    assert tessie.state["charge_state"]["charge_current_request"] == 11
    # Clouds: the house draws from the grid for long enough, and it stops.
    minutes(svc, live, clock, 8, spare=-2000)
    assert tessie.commands[-1] == ("stop_charging", {})
    kinds = [e["kind"] for e in svc.log()]
    assert kinds[:2] == ["charge", "solar"]  # the charge, summed up once it's stopped; the stop
    assert svc.log()[0]["text"].startswith("Charged 50% → 50%, ")


def test_a_car_waits_as_long_as_its_set_to(svc: TeslaService, provider: str, tessie: FakeTessie, live: FakeLive,
                                          clock: Clock) -> None:  # fmt: skip
    connect(svc, provider)
    svc.cars.update(svc.status()["vehicles"][0]["car"], {"car_phases": 3, "car_min_amps": 5, "car_amps": 16})
    status = svc.configure(VIN, {"mode": "solar", "start_after": 600})
    # The page gets each timing, as set or its default, and what each may be.
    c = status["vehicles"][0]["control"]
    assert (c["start_after"], c["stop_after"], c["average"]) == (600, control.STOP_AFTER, control.AVERAGE)
    assert status["timing"]["start_after"] == {"default": 180, "min": 0, "max": 1800}
    # Not after the usual few minutes: after ten.
    minutes(svc, live, clock, 6, spare=5000)
    assert tessie.commands == []
    minutes(svc, live, clock, 6, spare=5000)
    assert ("start_charging", {}) in tessie.commands
    with pytest.raises(TeslaSetupError, match="30 minutes"):
        svc.configure(VIN, {"start_after": 3600})
    # Back to its default.
    assert svc.configure(VIN, {"start_after": None})["vehicles"][0]["control"]["start_after"] == control.START_AFTER


def test_starting_in_the_tesla_app_puts_it_on_hold_until_unplugged(svc: TeslaService, provider: str,
                                                                   tessie: FakeTessie, live: FakeLive,
                                                                   clock: Clock) -> None:  # fmt: skip
    connect(svc, provider)
    svc.configure(VIN, {"mode": "solar"})
    tessie.charge(charging_state="Charging", charger_actual_current=16)
    minutes(svc, live, clock, 1, grid=8000)  # started by itself on plugging in, with no sun: stopped
    assert tessie.commands[-1] == ("stop_charging", {})
    tessie.charge(charging_state="Charging")  # started again in the app
    n = len(tessie.commands)
    minutes(svc, live, clock, 15, grid=8000)
    assert len(tessie.commands) == n  # left alone
    v = svc.status()["vehicles"][0]
    assert v["hold"] and "started outside" in v["hold"] and v["status"] == "charging"
    tessie.charge(charging_state="Disconnected")
    minutes(svc, live, clock, 1, grid=0)
    assert svc.status()["vehicles"][0]["hold"] is None


def test_a_start_the_car_took_but_never_began_is_tried_again_not_held(svc: TeslaService, provider: str,
                                                                     tessie: FakeTessie, live: FakeLive,
                                                                     clock: Clock) -> None:  # fmt: skip
    connect(svc, provider)
    svc.cars.update(svc.status()["vehicles"][0]["car"], {"car_phases": 3, "car_min_amps": 5, "car_amps": 16})
    svc.configure(VIN, {"mode": "solar"})
    takes = tessie.command

    def lazy(vin: str, name: str, **params: Any) -> bool:  # says yes to the start, and doesn't begin
        if name == "start_charging":
            tessie.commands.append((name, params))
            return True
        return takes(vin, name, **params)

    tessie.command = lazy  # type: ignore[method-assign]
    minutes(svc, live, clock, 5, spare=5000)
    assert tessie.commands.count(("start_charging", {})) == 1
    tessie.command = takes  # type: ignore[method-assign]
    minutes(svc, live, clock, 10, spare=5000)
    v = svc.status()["vehicles"][0]
    # Not on hold for the rest of the day: started again, and charging.
    assert v["hold"] is None and v["state"]["charging"]
    assert tessie.commands.count(("start_charging", {})) == 2
    assert any("didn't begin charging" in e["text"] for e in svc.log())
    # Once it's charged, a stop in the Tesla app is the household's: held.
    tessie.charge(charging_state="Stopped")
    minutes(svc, live, clock, 5, spare=5000)
    assert "stopped outside" in (svc.status()["vehicles"][0]["hold"] or "")


def test_charging_away_from_home_is_left_alone(svc: TeslaService, provider: str, tessie: FakeTessie,
                                               live: FakeLive, clock: Clock) -> None:  # fmt: skip
    connect(svc, provider)
    svc.configure(VIN, {"mode": "solar"})
    tessie.state["drive_state"] = {"latitude": -33.86, "longitude": 151.21}
    tessie.charge(charging_state="Charging")
    minutes(svc, live, clock, 10, grid=8000)
    assert tessie.commands == []
    v = svc.status()["vehicles"][0]
    # Through Tessie it's seen charging elsewhere; over Bluetooth it simply isn't heard.
    assert v["status"] == ("charging" if provider == "tessie" else "away")


def test_what_the_car_measures_sets_the_amps(svc: TeslaService, provider: str, tessie: FakeTessie, live: FakeLive,
                                             clock: Clock) -> None:  # fmt: skip
    connect(svc, provider)  # a Model Y from the catalog: three phases at 230 V in its details
    svc.configure(VIN, {"mode": "solar"})
    tessie.charge(charging_state="Charging", charger_actual_current=8, charge_current_request=8, charger_voltage=240,
                  charger_power=2)  # fmt: skip
    clock.t += 60
    svc.tick()
    v = svc.status()["vehicles"][0]
    assert (v["phases"], v["volts"], v["min_w"]) == (1, 240, 1200)
    assert "Charging on 1 phase at 240 V" in svc.log()[0]["text"]


def test_the_most_it_draws_is_what_the_car_says(svc: TeslaService, provider: str, tessie: FakeTessie) -> None:
    connect(svc, provider)  # a Model Y from the catalog: 11 kW on three phases, 16 A in its details
    tessie.charge(charge_current_request_max=20)  # its charger offers more
    svc.read()
    assert svc.status()["vehicles"][0]["max_amps"] == 20
    svc.command(VIN, {"action": "amps", "amps": 20})
    assert tessie.commands[-1] == ("set_charging_amps", {"amps": 20})
    with pytest.raises(TeslaSetupError):
        svc.command(VIN, {"action": "amps", "amps": 21})
    # Until the car says, it's its details' figure.
    tessie.charge(charge_current_request_max=None)
    svc.read()
    assert svc.status()["vehicles"][0]["max_amps"] == 16


def test_it_can_be_held_to_what_the_socket_takes(svc: TeslaService, provider: str, tessie: FakeTessie,
                                                 live: FakeLive, clock: Clock) -> None:  # fmt: skip
    connect(svc, provider)
    svc.cars.update(svc.status()["vehicles"][0]["car"], {"car_phases": 1, "car_min_amps": 5})
    tessie.charge(charge_current_request_max=32)  # the car could take 32 A, but the socket's 20 A
    svc.read()
    v = svc.configure(VIN, {"mode": "solar", "max_amps": 20})["vehicles"][0]
    assert (v["max_amps"], v["car_max_amps"], v["control"]["max_amps"]) == (20, 32, 20)
    # All the sun in the world: still 20 A, never more.
    minutes(svc, live, clock, 12, spare=9000)
    assert ("set_charging_amps", {"amps": 20}) in tessie.commands
    assert max(p["amps"] for n, p in tessie.commands if n == "set_charging_amps") == 20
    # Nor by hand.
    svc.configure(VIN, {"mode": "off"})
    with pytest.raises(TeslaSetupError, match="1 to 20"):
        svc.command(VIN, {"action": "amps", "amps": 21})
    # Let go: back to what the car says.
    v = svc.configure(VIN, {"max_amps": None})["vehicles"][0]
    assert v["max_amps"] == 32 and "max_amps" not in v["control"]
    for bad in (0, 49, 12.5, True, "20"):
        with pytest.raises(TeslaSetupError, match="whole amps"):
            svc.configure(VIN, {"max_amps": bad})


def test_a_command_from_the_page_holds_and_resume_lets_go(svc: TeslaService, provider: str,
                                                          tessie: FakeTessie) -> None:  # fmt: skip
    connect(svc, provider)
    svc.configure(VIN, {"mode": "solar"})
    v = svc.command(VIN, {"action": "start"})["vehicles"][0]
    assert tessie.commands == [("start_charging", {})] and v["hold"] == "Charging now, started here"
    assert (v["make"], v["model"], v["year"]) == ("Tesla", "Model Y", 2023)  # 7SAY…P…: a 2023 Model Y
    assert svc.command(VIN, {"action": "resume"})["vehicles"][0]["hold"] is None
    svc.read()
    svc.command(VIN, {"action": "limit", "percent": 90})
    assert tessie.commands[-1] == ("set_charge_limit", {"percent": 90})
    # What the car took shows at once, before it's next read: the page steps on from it.
    v = svc.command(VIN, {"action": "amps", "amps": 6})["vehicles"][0]
    assert (v["state"]["amps"], v["state"]["limit"]) == (6, 90)
    assert svc.command(VIN, {"action": "amps", "amps": 7})["vehicles"][0]["state"]["amps"] == 7
    for bad in ({"action": "amps", "amps": 40}, {"action": "limit", "percent": 20}, {"action": "honk"}):
        with pytest.raises(TeslaSetupError):
            svc.command(VIN, bad)


def test_a_car_can_be_left_out(svc: TeslaService, provider: str) -> None:
    connect(svc, provider)
    assert svc.remove(VIN)["vehicles"] == []
    with pytest.raises(TeslaSetupError):
        svc.remove(VIN)


def test_a_tesla_needs_no_dashboard_car(svc: TeslaService, provider: str, tessie: FakeTessie, live: FakeLive,
                                        clock: Clock) -> None:  # fmt: skip
    connect(svc, provider)
    car = svc.status()["vehicles"][0]["car"]
    assert svc.cars.delete(car)  # Manage → Integrations → Tesla → Details → remove
    tessie.charge(battery_level=64)
    minutes(svc, live, clock, 2, grid=500)
    v = svc.status()["vehicles"][0]
    # Its model's figures instead (a Model Y: 5 A on three phases), and its battery's size; its level kept by VIN.
    assert v["car"] is None and v["min_w"] == 5 * 230 * 3
    model = "tesla-model-y-lr" if provider == "tessie" else "tesla-model-y-rwd"
    assert svc._battery_kwh(VIN) == {"tesla-model-y-lr": 75, "tesla-model-y-rwd": 57.5}[model]
    assert svc.car_levels(VIN, int(clock()) - 3600, int(clock()) + 1)["points"][-1]["soc"] == 64
    assert svc.history.last_read(VIN, int(clock()))[1] == 64  # type: ignore[index]
    # Tied to a car again, and untied.
    made = svc.cars.create({"name": "Zappy", "model": model})["id"]
    assert svc.configure(VIN, {"car": made})["vehicles"][0]["car"] == made
    assert svc.configure(VIN, {"car": None})["vehicles"][0]["car"] is None


def test_the_api_never_shows_the_token(config: Config, tessie: FakeTessie, radio: FakeRadio) -> None:
    app = create_app(config, poll=False, serve_dashboard=False)
    tesla = app.state.services.tesla
    tesla._tessie, tesla._radio, tesla._spawn = (lambda _: tessie), radio, (lambda fn: fn())
    with TestClient(app) as client:
        assert client.get("/api/tesla").json()["connected"] is False
        r = client.put("/api/tesla/tessie", json={"token": TOKEN})
        assert r.status_code == 200 and TOKEN not in r.text
        r = client.put(f"/api/tesla/vehicles/{VIN}", json={"mode": "solar"})
        assert r.json()["vehicles"][0]["control"]["mode"] == "solar"
        assert client.put(f"/api/tesla/vehicles/{VIN}", json={"mode": "plan"}).status_code == 422
        assert client.put(f"/api/tesla/vehicles/{VIN}", json={"mode": "x"}).status_code == 422
        assert client.get("/api/live").json()["system"]["ev_connected"] is True
        r = client.post("/api/tesla/bluetooth", json={"vin": VIN})
        assert r.status_code == 200 and "PRIVATE KEY" not in r.text
        status = client.get("/api/tesla").json()
        assert status["provider"] == "bluetooth" and status["vehicles"][0]["control"]["mode"] == "solar"
        assert client.post("/api/tesla/bluetooth", json={"vin": "nope"}).status_code == 422
        assert client.delete("/api/tesla").json()["connected"] is False


# -- following a car only as closely as it could charge ------------------------------------------------------------


def steps(start: float, hours: list[tuple[float, float]]) -> list[dict[str, Any]]:
    """Hourly forecast steps from `start`: (solar kW, home use kW) each."""
    return [
        {"start": int(start) + 3600 * i, "dur": 3600, "pv_kw": pv, "load_kw": load}
        for i, (pv, load) in enumerate(hours)
    ]


def test_with_the_home_battery_first_the_car_waits_for_it_to_fill() -> None:
    morning = steps(0, [(0, 0.5), (3, 0.5), (8, 0.5), (8, 0.5)])
    car_first = control.spare_ahead(morning, first="car", soc=0.5, cap=10, reserve=0.1, max_kw=5)
    assert control.next_chance(car_first, 0, 3450) == 7200  # 7.5 kW over in the third hour
    first = control.spare_ahead(morning, first="battery", soc=0.2, cap=10, reserve=0.1, max_kw=5)
    # The battery (at 40% by then) takes 5 kW of the third hour and the last 1 kWh of the fourth: the car's chance
    # is the fourth.
    assert [round(w) for _, _, w in first] == [0, 0, 2500, 6500]
    assert control.next_chance(first, 0, 3450) == 10800
    assert control.next_chance(first, 0, 9000) is None


def test_shared_the_home_battery_keeps_just_what_it_needs_to_be_full_by_the_end_of_the_day() -> None:
    # Night, then 2.5, 7.5 and 7.5 kW over the home's use, then night again and the next day's sun.
    day = steps(0, [(0, 0.5), (3, 0.5), (8, 0.5), (8, 0.5), (0, 0.5), (5, 0.5)])
    # At 80% of 10 kWh it needs 2.2 kWh (with the margin), of the 12.5 kWh it could take before the sun's gone
    # (at most 5 kW an hour): 17.6% of the sun it could take is kept for it, the rest is the car's.
    share, need = control.battery_share(day, 0, soc=0.8, cap=10, max_kw=5)
    assert (round(share, 3), round(need, 1)) == (0.176, 2.2)
    ahead = control.spare_ahead(day, first="shared", soc=0.8, cap=10, reserve=0.1, max_kw=5, share=share)
    assert [round(w) for _, _, w in ahead][1:4] == [2060, 6620, 6620]
    # Not enough sun to fill it: it's all the battery's, as with the battery first. Full, or no battery: none.
    assert control.battery_share(day, 0, soc=0.0, cap=20, max_kw=5)[0] == 1
    assert control.battery_share([], 0, soc=0.5, cap=10, max_kw=5)[0] == 1
    assert control.battery_share(day, 0, soc=0.99, cap=10, max_kw=5)[0] == 0
    assert control.battery_share(day, 0, soc=0.5, cap=0, max_kw=5)[0] == 0
    # Now: 5 kW over (2 kW exported, 3 kW into the battery), a fifth of what the battery could take kept for it.
    r = {"grid_power": -2000, "battery_power": -3000}
    assert control.spare_w(r, 0, first="shared", home_soc=50, battery_max_w=5000, share=0.2) == 4000
    assert control.spare_w(r, 0, first="shared", home_soc=50, battery_max_w=5000, share=1) == 0


def test_readiness() -> None:
    plugged = car(charging_state="Stopped")
    now = 1_800_000_000
    assert control.readiness(car(charging_state="Charging"), "off", False, None, None, None, now) == "active"
    assert control.readiness(plugged, "off", False, now, 5000, 3450, now) == "quiet"
    assert control.readiness(plugged, "solar", True, now, 5000, 3450, now) == "quiet"  # on hold
    assert control.readiness(car(charging_state="Disconnected"), "solar", False, now, 5000, 3450, now) == "quiet"
    assert control.readiness(plugged, "solar", False, None, 5000, 3450, now) == "ready"  # spare solar now
    assert control.readiness(plugged, "solar", False, now + control.LEAD, None, 3450, now) == "ready"
    assert control.readiness(plugged, "solar", False, now + control.LEAD + 60, None, 3450, now) == "quiet"


class FakeForecast:
    def __init__(self, clock: Clock, hours: list[tuple[float, float]]) -> None:
        self.start = clock()
        self.hours = hours

    def steps(self, now: int, days: int = 2) -> list[dict[str, Any]]:
        return [s for s in steps(self.start, self.hours) if s["start"] + s["dur"] > now]


@pytest.fixture
def ble(svc: TeslaService, radio: FakeRadio, tessie: FakeTessie, live: FakeLive, clock: Clock) -> TeslaService:
    """Paired over Bluetooth, plugged in and not charging, in solar mode, at night."""
    connect(svc, "bluetooth")
    svc.cars.update(svc.status()["vehicles"][0]["car"], {"car_phases": 3, "car_min_amps": 5, "car_amps": 16})
    svc.configure(VIN, {"mode": "solar", "first": "car"})
    live.reading(grid=500)
    clock.t += 1
    svc.tick()
    radio.asleep = True
    return svc


def test_with_no_chance_of_charging_the_car_is_left_to_sleep(ble: TeslaService, radio: FakeRadio, live: FakeLive,
                                                              clock: Clock) -> None:  # fmt: skip
    radio.asked.clear()
    minutes(ble, live, clock, 30, grid=500)
    assert len(radio.asked) == 6  # every five minutes
    assert all(not wake for _, wake in radio.asked)
    assert ble.history.wakes(VIN, 0, 2**40) == []  # not woken all night
    v = ble.status()["vehicles"][0]
    assert (v["follow"], v["solar_from"], v["wake_at"]) == ("quiet", None, None)
    assert v["state"]["asleep"] and v["state"]["plugged"]  # its last reading stands


def test_the_car_is_woken_ahead_of_spare_solar(ble: TeslaService, radio: FakeRadio, tessie: FakeTessie,
                                               live: FakeLive, clock: Clock) -> None:  # fmt: skip
    clock.t += 9.5 * 3600  # 3:30 in the morning in Brisbane, in January: the sun's up a little after five
    ble.forecast = FakeForecast(clock, [(0, 0.5)] * 3 + [(6, 0.5)] * 3)  # spare from three hours on (6:30)
    ble._ahead = None
    sun = int(clock.t) + 3 * 3600  # the fourth hour
    v = ble.status()["vehicles"][0]
    assert v["follow"] == "quiet" and v["solar_from"] == sun and v["wake_at"] == sun - control.LEAD
    radio.asked.clear()
    minutes(ble, live, clock, 155, grid=500)  # to five minutes after it's due to be woken (2½ hours on)
    woken = [i for i, (_, wake) in enumerate(radio.asked) if wake]
    assert woken and not radio.asleep
    assert len(radio.asked[: woken[0]]) <= 30  # left alone until then: every half hour at night, then every five
    assert ble.status()["vehicles"][0]["follow"] == "ready"
    [wake] = ble.history.wakes(VIN, 0, 2**40)
    assert wake["reason"] == "ready" and "Woke the car to get it ready for spare solar" in [
        e["text"] for e in ble.log()
    ]
    n = len(radio.asked)
    minutes(ble, live, clock, 5, grid=500)
    assert len(radio.asked) - n == 5  # each minute, kept awake
    # The sun comes up: it starts once it has lasted, already awake.
    minutes(ble, live, clock, 6, spare=5000)
    assert ("start_charging", {}) in tessie.commands
    minutes(ble, live, clock, 1, spare=5000)  # read again after the command
    assert ble.status()["vehicles"][0]["follow"] == "active"


# -- details beyond the charge --------------------------------------------------------------------------------------


def test_details_from_tessie() -> None:
    last = last_state(scheduled_charging_mode="StartAt", scheduled_charging_start_time_minutes=1320,
                      charger_pilot_current=16, conn_charge_cable="IEC")  # fmt: skip
    last |= {
        "climate_state": {"inside_temp": 22.5, "outside_temp": 18.0, "climate_keeper_mode": "dog",
                          "cabin_overheat_protection": "FanOnly"},
        "vehicle_state": {"timestamp": 1_800_000_000_000, "locked": False, "df": 1, "rp_window": 1,
                          "sentry_mode": True, "odometer": 1000, "car_version": "2026.32.6 abc",
                          "tpms_pressure_fl": 2.9, "tpms_hard_warning_rr": True,
                          "software_update": {"status": "available", "version": "2026.38.1 def"},
                          "media_info": {"media_playback_status": "Playing", "now_playing_title": "Song"}},
    }  # fmt: skip
    d = details.from_fleet(last)
    assert d["status"]["data"] == {"locked": False, "open": ["Driver door"], "user_present": None, "gear": "P"}
    assert d["charging"]["data"]["pilot_amps"] == 16 and d["charging"]["data"]["cable"] == "IEC"
    assert d["schedule"]["data"]["mode"] == "start_at" and d["schedule"]["data"]["start_minutes"] == 1320
    assert "Scheduled charging is on" in (details.overrides_solar(d["schedule"]["data"]) or "")
    assert d["security"]["data"] == {"sentry": "Armed", "sentry_available": None, "valet": None,
                                     "windows_open": ["Rear right"]}  # fmt: skip
    assert d["driving"]["data"]["odometer_km"] == 1609.3
    assert d["software"]["data"] == {"version": "2026.32.6", "update": {"status": "available", "version": "2026.38.1",
                                     "download_pct": None, "install_pct": None, "scheduled_at": None, "minutes": None}}  # fmt: skip
    assert d["tyres"]["data"]["warnings"] == ["rr"] and d["media"]["data"]["title"] == "Song"
    assert details.parked_draw(d) == ["Sentry mode (about 250 W)", "Dog mode"]


def test_details_over_bluetooth() -> None:
    charge = last_state(scheduled_charging_mode="ScheduledChargingModeOff")["charge_state"]
    extras = {g: (100, raw) for g, raw in BLE_EXTRAS.items() if g != "media"}
    d = details.from_ble({"locked": True, "open": [], "user_present": False, "gear": "P"}, 90, charge, 80, extras,
                         {"media": (100, "Not for this key")})  # fmt: skip
    assert d["status"]["as_of"] == 90 and d["charging"]["as_of"] == 80
    assert d["schedule"]["data"]["mode"] == "off"
    assert d["schedule"]["data"]["charge_schedules"] == [
        {"name": "Nights", "days": ["Mon", "Tue", "Wed", "Thu", "Fri"], "start": 1320, "end": None,
         "one_time": False, "enabled": True}
    ]  # fmt: skip
    assert "charge schedule" in (details.overrides_solar(d["schedule"]["data"]) or "")
    assert d["climate"]["data"]["cabin_overheat"] == "on" and d["security"]["data"]["sentry"] == "Armed"
    assert d["driving"]["data"]["odometer_km"] == 16093.4 and d["driving"]["data"]["gear"] == "P"
    assert d["software"]["data"]["update"]["status"] == "downloading"
    assert d["media"] == {"as_of": 100, "refused": "Not for this key"}
    # 41 °C inside: cabin overheat protection is running, and sentry's on.
    assert details.parked_draw(d) == ["Sentry mode (about 250 W)", "Cabin overheat protection"]


def test_details_are_read_only_while_the_car_is_awake(ble: TeslaService, radio: FakeRadio, live: FakeLive,
                                                       clock: Clock) -> None:  # fmt: skip
    radio.extras_asked.clear()
    minutes(ble, live, clock, 30, grid=500)  # asleep all along
    assert all(not e for e in radio.extras_asked)  # quiet and asleep: nothing more is asked of it
    d = ble.details(VIN)
    assert d["refresh_wakes"] and d["groups"]["status"]["data"]["locked"] is True  # its free status, still read
    assert "climate" in d["groups"]  # what was read when it was paired, while it was awake, stands


def test_a_refresh_asks_before_waking(ble: TeslaService, radio: FakeRadio) -> None:
    with pytest.raises(TeslaSetupError) as e:
        ble.refresh_details(VIN, False)
    assert e.value.status == 409 and radio.asleep
    d = ble.refresh_details(VIN, True)
    assert not radio.asleep and not d["refresh_wakes"]
    assert set(d["groups"]) == set(details.GROUPS)
    assert ble.log()[0]["text"] == "Woke the car to read its details"
    assert [w["reason"] for w in ble.history.wakes(VIN, 0, 2**40)] == ["refresh"]


def test_groups_the_key_may_not_read_are_said_so(svc: TeslaService, radio: FakeRadio) -> None:
    radio.refuse = {"media"}
    connect(svc, "bluetooth")
    d = svc.refresh_details(VIN, True)
    assert "refused" in d["groups"]["media"] and "data" in d["groups"]["tyres"]


def test_details_through_tessie(svc: TeslaService, tessie: FakeTessie) -> None:
    tessie.state["vehicle_state"] = {"locked": True, "sentry_mode": False, "odometer": 10}
    connect(svc, "tessie")
    assert svc.details(VIN)["groups"]["driving"]["data"]["odometer_km"] == 16.1
    tessie.state["state"] = "asleep"
    with pytest.raises(TeslaSetupError):
        svc.refresh_details(VIN, False)
    svc.refresh_details(VIN, True)
    assert tessie.refreshed == [False, True]


# -- in and out ------------------------------------------------------------------------------------------------------


def leave(tessie: FakeTessie) -> None:
    tessie.charge(charging_state="Disconnected")
    tessie.state["drive_state"] = {"latitude": -33.86, "longitude": 151.21}  # Sydney: away (and out of range)


def come_home(tessie: FakeTessie, soc: float, odometer_mi: float) -> None:
    tessie.charge(battery_level=soc)
    tessie.state["drive_state"] = {"latitude": HOME[0], "longitude": HOME[1]}
    tessie.state["vehicle_state"] = {"odometer": odometer_mi}


def test_time_away_is_logged_with_what_it_used(svc: TeslaService, provider: str, tessie: FakeTessie,
                                               radio: FakeRadio, live: FakeLive, clock: Clock) -> None:  # fmt: skip
    tessie.charge(battery_level=70)
    tessie.state["vehicle_state"] = {"odometer": 1000}
    BLE_EXTRAS["driving"] = {"drive_state": {"odometer_in_hundredths_of_a_mile": 100_000}}
    connect(svc, provider)
    svc.cars.update(svc.status()["vehicles"][0]["car"], {"car_battery_kwh": 75})
    minutes(svc, live, clock, 5, grid=500)
    leave(tessie)
    minutes(svc, live, clock, 30, grid=500)
    assert svc.history.open(VIN, "away") is not None
    assert "Left home at 70%" in [e["text"] for e in svc.log()]
    come_home(tessie, 50, 1075)  # 75 miles: 120.7 km
    BLE_EXTRAS["driving"] = {"drive_state": {"odometer_in_hundredths_of_a_mile": 107_500}}
    if provider == "bluetooth":
        svc.refresh_details(VIN, False)  # (its details are otherwise read every 15 minutes)
    minutes(svc, live, clock, 6, grid=500)
    h = svc.car_history(VIN)
    [trip] = [s for s in h["sessions"] if s["kind"] == "away"]
    assert (trip["soc_start"], trip["soc_end"], trip["soc_change"], trip["used_kwh"]) == (70, 50, -20, 15.0)
    assert trip["km"] == 120.7 and trip["kwh_per_100km"] == 12.4
    assert svc.log()[0]["text"] == "Back home at 50% after 121 km. Used 20% (about 15 kWh)"
    day = svc.car_levels(VIN, int(clock()) - 86400, int(clock()) + 1)
    socs = [p["soc"] for p in day["points"]]
    assert socs[0] == 70 and socs[-1] == 50  # left at 70, back at 50: the page draws the line between
    [away] = day["away"]
    assert away["end"] > away["start"] and day["charging"] == []
    with pytest.raises(TeslaSetupError):
        svc.car_levels(VIN, 0, 10 * 86400)
    BLE_EXTRAS["driving"] = {"drive_state": {"odometer_in_hundredths_of_a_mile": 1_000_000, "shift_state": {"P": {}}}}


def test_a_moment_out_of_range_is_not_a_trip(svc: TeslaService, tessie: FakeTessie, live: FakeLive,
                                             clock: Clock) -> None:  # fmt: skip
    connect(svc, "bluetooth")
    minutes(svc, live, clock, 2, grid=500)
    tessie.state["drive_state"] = {"latitude": -33.86, "longitude": 151.21}  # not heard…
    minutes(svc, live, clock, 5, grid=500)
    tessie.state["drive_state"] = {"latitude": HOME[0], "longitude": HOME[1]}  # …and back within ten minutes
    minutes(svc, live, clock, 30, grid=500)
    assert svc.car_history(VIN)["sessions"] == []


def test_charging_at_home_is_counted_with_its_grid_share(svc: TeslaService, provider: str, tessie: FakeTessie,
                                                          live: FakeLive, clock: Clock) -> None:  # fmt: skip
    connect(svc, provider)
    svc.configure(VIN, {"mode": "off"})
    tessie.charge(charging_state="Charging", charger_actual_current=10, charge_current_request=10,
                  charger_voltage=230, charger_phases=3, charger_power=7, battery_level=40)  # fmt: skip
    start = int(clock())
    minutes(svc, live, clock, 60, grid=1725)  # 6.9 kW into the car, a quarter of it from the grid
    tessie.charge(charging_state="Stopped", battery_level=48)
    minutes(svc, live, clock, 2, grid=0)
    [charge] = svc.car_history(VIN)["sessions"]
    assert charge["kind"] == "charge" and (charge["soc_start"], charge["soc_end"]) == (40, 48)
    assert charge["kwh"] == pytest.approx(6.9, abs=0.3) and charge["solar_share"] == pytest.approx(0.75, abs=0.01)
    assert svc.log()[0]["text"].startswith("Charged 40% → 48%, ")
    # The Home page's car line: what it drew, 5 minutes at a time.
    w = svc.history.charged_w(start, int(clock()))
    assert len(w) >= 11 and all(v == pytest.approx(6900, rel=0.25) for v in list(w.values())[1:-1])


def test_a_command_to_a_sleeping_car_counts_as_a_wake(ble: TeslaService, radio: FakeRadio, live: FakeLive,
                                                      clock: Clock) -> None:  # fmt: skip
    minutes(ble, live, clock, 6, grid=500)  # read again: asleep
    v = ble.command(VIN, {"action": "limit", "percent": 90})["vehicles"][0]
    assert [w["reason"] for w in ble.history.wakes(VIN, 0, 2**40)] == ["command"]
    # It's awake now: another command before it's next read doesn't count as waking it again.
    assert v["state"]["asleep"] is False and ble.details(VIN)["refresh_wakes"] is False
    ble.command(VIN, {"action": "amps", "amps": 6})
    assert len(ble.history.wakes(VIN, 0, 2**40)) == 1


def test_a_change_from_the_page_doesnt_wait_on_a_read(ble: TeslaService, radio: FakeRadio, live: FakeLive,
                                                      clock: Clock) -> None:  # fmt: skip
    # Over Bluetooth a read takes seconds (finding the car, talking to it): the page's changes go ahead meanwhile.
    reading, done = threading.Event(), threading.Event()
    read = radio.read

    def slow(*args: Any, **kwargs: Any) -> dict[str, Any]:
        reading.set()
        done.wait(5)
        return read(*args, **kwargs)

    radio.read = slow  # type: ignore[method-assign]
    clock.t += POLL_IDLE
    loop = threading.Thread(target=ble.tick)
    loop.start()
    assert reading.wait(5)
    t = time.monotonic()
    assert ble.configure(VIN, {"first": "shared"})["vehicles"][0]["control"]["first"] == "shared"
    assert time.monotonic() - t < 1
    done.set()
    loop.join(5)
    assert not loop.is_alive() and ble.status()["vehicles"][0]["control"]["first"] == "shared"


def test_shared_says_what_the_home_battery_keeps(svc: TeslaService, tessie: FakeTessie, live: FakeLive) -> None:
    connect(svc, "tessie")
    assert svc.status()["vehicles"][0]["share"] is None  # the home battery first: nothing to share
    live.reading(grid=0, soc=60)
    v = svc.configure(VIN, {"mode": "solar", "first": "shared"})["vehicles"][0]
    # Without a forecast there's no knowing it'd be full in time: the sun's all the battery's until it is.
    assert v["control"]["first"] == "shared" and v["share"] == {"battery": 1.0, "need_kwh": 4.4}


def test_the_page_knows_when_the_car_is_next_read(ble: TeslaService, radio: FakeRadio, clock: Clock) -> None:
    status = ble.status()
    assert status["next_read"] >= int(clock()) and status["reading"] is False
    # The car didn't answer: the page says so, and when it's tried again.
    radio.fail = TeslaError("The car didn't answer over Bluetooth in time.")
    clock.t += POLL_IDLE
    ble.tick()
    status = ble.status()
    assert status["error"] and status["next_read"] == int(clock()) + POLL_ACTIVE


def test_a_bluetooth_timeout_says_where_it_failed_and_how_strong_the_car_was_heard() -> None:
    from tesla_fleet_api.exceptions import BluetoothTimeout

    async def weak() -> None:
        bluetooth._TALK.get()["rssi"] = -91
        bluetooth._step("reading its charge")
        raise BluetoothTimeout()

    with pytest.raises(TeslaError) as e:
        bluetooth._converse(weak)
    assert str(e.value).startswith("The car didn't answer over Bluetooth in time while reading its charge. Its signal was"
                                   " weak (−91 dBm). The server's Bluetooth adapter may be too far")  # fmt: skip

    async def strong() -> None:
        bluetooth._TALK.get()["rssi"] = -60
        bluetooth._step("setting its charging current")
        raise BluetoothTimeout()

    with pytest.raises(TeslaError) as e:
        bluetooth._converse(strong)
    assert str(e.value) == ("The car didn't answer over Bluetooth in time while setting its charging current. Its "
                            "signal was strong (−60 dBm).")  # fmt: skip
    assert bluetooth.signal(None) == "unknown" and bluetooth.signal(-78) == "fair (−78 dBm)"


def test_a_link_that_fails_is_tried_again_and_its_error_says_what_bluetooth_said() -> None:
    from bleak.exc import BleakDBusError
    from tesla_fleet_api.exceptions import BluetoothTransportError

    tries: list[int] = []
    pauses: list[float] = []

    async def flaky() -> str:
        tries.append(1)
        bluetooth._TALK.get()["rssi"] = -62
        bluetooth._step("connecting")
        if len(tries) == 1:
            raise BluetoothTransportError() from BleakDBusError(
                "org.bluez.Error.Failed", ["le-connection-abort-by-local"]
            )
        return "read"

    # Heard well, but the first link failed: tried again after a pause, and what it read stands.
    assert bluetooth._converse(flaky, pauses.append) == "read"
    assert len(tries) == 2 and pauses == [bluetooth.RETRY_PAUSE]

    async def never() -> None:
        bluetooth._TALK.get()["rssi"] = -62
        bluetooth._step("connecting")
        raise BluetoothTransportError() from BleakDBusError("org.bluez.Error.Failed", ["le-connection-abort-by-local"])

    # Failing every time: the error says it was heard, that the link is what failed, and what Bluetooth said.
    with pytest.raises(TeslaError) as e:
        bluetooth._converse(never, pauses.append)
    assert str(e.value) == ("The car was heard, but wouldn't take a Bluetooth connection (tried 2 times) while "
                            "connecting. Its signal was strong (−62 dBm). (Bluetooth said: "
                            "le-connection-abort-by-local)")  # fmt: skip


def test_the_scan_runs_until_the_conversation_is_over(monkeypatch: pytest.MonkeyPatch) -> None:
    # BlueZ forgets a car heard only in passing once scanning stops: so it isn't stopped before connecting.
    import bleak
    import tesla_fleet_api.tesla.bluetooth as tb

    said: list[str] = []
    scanning: list[bool] = []

    class Scanner:
        def __init__(self, hear: Any) -> None:
            self.hear = hear

        async def start(self) -> None:
            said.append("scan")
            scanning.append(True)
            dev = SimpleNamespace(name=None)
            self.hear(dev, SimpleNamespace(local_name="someone else", rssi=-50))
            if heard:
                self.hear(dev, SimpleNamespace(local_name=bluetooth.ble_name(VIN), rssi=-63))

        async def stop(self) -> None:
            said.append("stop")
            scanning.append(False)

    class Car:
        async def connect(self) -> None:
            said.append(f"connect while scanning={scanning[-1]}")

        async def disconnect(self) -> None:
            said.append(f"disconnect while scanning={scanning[-1]}")

    car = Car()
    monkeypatch.setattr(bleak, "BleakScanner", Scanner)
    monkeypatch.setattr(
        tb, "TeslaBluetooth", lambda: SimpleNamespace(vehicles=SimpleNamespace(create=lambda *a, **k: car))
    )
    monkeypatch.setattr(bluetooth, "SCAN_SECONDS", 0.05)
    key = bluetooth.new_key()

    async def then(c: Any) -> str:
        said.append(f"talk while scanning={scanning[-1]}")
        return "read"

    heard = True
    assert bluetooth._converse(lambda: bluetooth._talk(VIN, key, then, wake=False)) == "read"
    assert said == ["scan", "connect while scanning=True", "talk while scanning=True",
                    "disconnect while scanning=True", "stop"]  # fmt: skip
    # Not heard: nothing to talk to, and the scan's stopped all the same.
    heard = False
    said.clear()
    assert bluetooth._converse(lambda: bluetooth._talk(VIN, key, then, wake=False)) is None
    assert said == ["scan", "stop"]


def test_a_failed_connection_says_why_its_first_try_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    # bleak-retry-connector tries several times, and its error is only the last try's: after a first failure, that's
    # often just that BlueZ has forgotten the car. The first try's reason (from its debug log) is what's shown.
    import logging

    import bleak
    import tesla_fleet_api.tesla.bluetooth as tb
    from bleak.exc import BleakError
    from tesla_fleet_api.exceptions import BluetoothTransportError

    retry_log = logging.getLogger("bleak_retry_connector")
    path = "/org/bluez/hci1/dev_30_AF_7E_F2_62_73"

    class Scanner:
        def __init__(self, hear: Any) -> None:
            self.hear = hear

        async def start(self) -> None:
            dev = SimpleNamespace(name=None, details={"path": path, "props": {"AddressType": "public"}})
            self.hear(dev, SimpleNamespace(local_name=bluetooth.ble_name(VIN), rssi=-60))

        async def stop(self) -> None: ...

    class Car:
        async def connect(self) -> None:
            retry_log.debug("%s - %s: Connection attempt: %s", VIN, "30:AF", 1)
            retry_log.debug("%s - %s: Failed to connect: %s, device_missing: %s, backing off: %s (attempt: %s)",
                            VIN, "30:AF", "[org.bluez.Error.Failed] le-connection-abort-by-local", False, 0.25, 1)  # fmt: skip
            retry_log.debug("%s - %s: Timed out trying to connect (attempt: %s)", VIN, "30:AF", 2)
            retry_log.debug("%s - %s: Failed to connect: %s, device_missing: %s, backing off: %s (attempt: %s)",
                            VIN, "30:AF", "device 'dev_30_AF_7E_F2_62_73' not found", True, 4.0, 3)  # fmt: skip
            raise BluetoothTransportError() from BleakError("device 'dev_30_AF_7E_F2_62_73' not found")

        async def disconnect(self) -> None: ...

    monkeypatch.setattr(bleak, "BleakScanner", Scanner)
    monkeypatch.setattr(
        tb, "TeslaBluetooth", lambda: SimpleNamespace(vehicles=SimpleNamespace(create=lambda *a, **k: Car()))
    )
    key = bluetooth.new_key()

    async def then(c: Any) -> None: ...

    level = retry_log.level
    with pytest.raises(TeslaError) as e:
        bluetooth._converse(lambda: bluetooth._talk(VIN, key, then, wake=False), lambda _: None)
    assert str(e.value).endswith("(Bluetooth said: le-connection-abort-by-local; then device 'dev_30_AF_7E_F2_62_73' "
                                 "not found)")  # fmt: skip
    assert retry_log.level == level and retry_log.propagate and not retry_log.handlers  # left as it was


def test_a_car_that_doesnt_wake_is_left_asleep_for_a_while(ble: TeslaService, radio: FakeRadio, live: FakeLive,
                                                           clock: Clock) -> None:  # fmt: skip
    # The key can't wake it: the dashboard's just started (its charge unknown), so it's woken to be read, and doesn't.
    radio.wakes = False
    radio.asleep = True
    ble._bluetooth._charge.clear()  # type: ignore[union-attr]
    radio.asked.clear()
    wakes = lambda: sum(1 for _, wake in radio.asked if wake)  # noqa: E731
    minutes(ble, live, clock, 6, grid=500)
    v = ble.status()["vehicles"][0]
    assert ble.status()["error"] is None and v["state"]["asleep"] is True  # asleep, not an error
    assert wakes() == 1
    # Missed once: tried again in a minute (a driver's key can miss once), not left for half an hour.
    assert "didn't wake up" in ble.log()[0]["text"] and "tried again in 1 min" in ble.log()[0]["text"]
    # Missing again and again, it's tried less and less often (read each five minutes here, with no sun to spare)...
    minutes(ble, live, clock, 20, grid=500)
    assert wakes() == 4  # and woken at the reads 5, 10 and 20 minutes on
    assert 1500 < ble.status()["vehicles"][0]["no_wake_until"] - clock() <= bluetooth.WAKE_BACKOFF[-1]
    # ...settling at half an hour, when it isn't asked to wake again, only checked without waking it.
    minutes(ble, live, clock, 20, grid=500)
    assert wakes() == 4
    # Once it's awake (woken from the Tesla app), its charge is read at the next check and it can be woken again, from
    # a minute.
    radio.asleep = False
    minutes(ble, live, clock, 35, grid=500)
    assert ble.status()["vehicles"][0]["no_wake_until"] is None
    assert not ble._bluetooth._missed  # type: ignore[union-attr]


def test_a_car_that_misses_a_wake_with_spare_solar_is_tried_again_soon(ble: TeslaService, radio: FakeRadio,
                                                                        live: FakeLive, clock: Clock) -> None:  # fmt: skip
    # Asleep with sun to spare: its first wake misses, and it's tried again a minute later, so it still starts soon
    # (not half an hour on).
    radio.wakes = False
    radio.asleep = True
    ble._bluetooth._charge.clear()  # type: ignore[union-attr]
    minutes(ble, live, clock, 4, grid=-4000)
    assert "tried again in 1 min" in ble.log()[0]["text"]
    radio.wakes = True
    minutes(ble, live, clock, 6, grid=-4000)
    assert ble.status()["vehicles"][0]["state"]["asleep"] is False


def test_a_car_plugged_in_while_the_dashboard_wasnt_looking_still_charges_from_the_sun(
    ble: TeslaService, radio: FakeRadio, tessie: FakeTessie, live: FakeLive, clock: Clock
) -> None:
    # Read last while unplugged, full to its limit (it charged yesterday, then drove off)...
    radio.asleep = False
    tessie.charge(charging_state="Disconnected", battery_level=80, charge_limit_soc=80)
    minutes(ble, live, clock, 6, grid=500)
    assert ble.status()["vehicles"][0]["state"]["plugged"] is False
    # ...then home at 50% late in the evening and plugged in, asleep again before it was read (the phones nearby
    # taking every connection, say).
    clock.t += 4 * 3600
    tessie.charge(charging_state="Stopped", battery_level=50)
    radio.asleep = True
    minutes(ble, live, clock, 60, grid=500)
    assert radio.asleep and ble.history.wakes(VIN, 0, 2**40) == []  # not woken at night
    assert ble.status()["vehicles"][0]["state"]["plugged"] is True  # its port's open: plugged in
    # The next morning, with the sun to spare: woken, read (50%, not full), and charging.
    clock.t += 9 * 3600
    minutes(ble, live, clock, 10, spare=5000)
    assert ("start_charging", {}) in tessie.commands
    assert ble.status()["vehicles"][0]["state"]["soc"] == 50
    assert "Woke the car to read it after it was plugged in" in [e["text"] for e in ble.log()]


def test_a_car_whose_port_opened_while_it_slept_is_woken_once_by_day_to_be_read() -> None:
    clock = Clock()
    unplugged = last_state(charging_state="Disconnected", battery_level=80)["charge_state"]
    plugged = last_state(charging_state="Stopped", battery_level=50)["charge_state"]
    asleep_open = {"heard": True, "asleep": True, "port_open": True, "charge_state": None}
    radio = ScriptedRadio(
        {"heard": True, "asleep": False, "port_open": False, "charge_state": unplugged},
        asleep_open,
        asleep_open,
        asleep_open,
        {"heard": True, "asleep": False, "port_open": True, "charge_state": plugged, "woke": True},
        asleep_open,
    )
    client = BluetoothClient("key", lambda: [VIN], radio, clock)  # type: ignore[arg-type]
    client.vehicles({VIN: "quiet"})
    clock.t += 300
    seen = client.vehicles({VIN: "night"})[0]["last_state"]
    assert seen["charge_state"]["charging_state"] == "Stopped"  # its port's open: plugged in
    assert radio.asked[1] == (False, False, False)
    clock.t += 1800
    client.vehicles({VIN: "night"})
    assert radio.asked[2] == (True, False, False)  # its charge read if it's awake (it isn't), and never woken at night
    clock.t += 1800
    client.vehicles({VIN: "quiet"})  # by day: its last reading is from before it was plugged in, so it's woken
    assert radio.asked[3] == (True, True, False)
    assert client.vehicles({VIN: "quiet"})[0]["woke"] == "plugged"
    clock.t += 300
    client.vehicles({VIN: "quiet"})  # read since: left to sleep again
    assert radio.asked[5] == (False, False, True)


def test_an_asleep_car_isnt_charging_whatever_it_last_said() -> None:
    clock = Clock()
    charging = last_state(charging_state="Charging", charger_actual_current=8)["charge_state"]
    radio = ScriptedRadio(
        {"heard": True, "asleep": False, "port_open": True, "charge_state": charging},
        {"heard": True, "asleep": True, "port_open": True, "charge_state": None},
    )
    client = BluetoothClient("key", lambda: [VIN], radio, clock)  # type: ignore[arg-type]
    client.vehicles({VIN: "active"})
    clock.t += 60
    state = control.parse(VIN, client.vehicles({VIN: "active"})[0]["last_state"], HOME, in_range=True)
    assert state.asleep and state.plugged and not state.charging


class SleepyCar:
    """A car asleep and plugged in, as tesla-fleet-api gives it: asking for its charge never wakes it (the library
    wakes a car only for a command); it waits out the car's silence and fails. wake_up wakes it, if it will."""

    def __init__(self, wakes: bool = True) -> None:
        self.wakes, self.awake = wakes, False
        self.said: list[Any] = []

    async def vehicle_state(self) -> Any:
        from tesla_protocol.command import vcsec_pb2 as vc

        s = vc.VehicleStatus(vehicleSleepStatus=vc.VehicleSleepStatus_E.VEHICLE_SLEEP_STATUS_AWAKE if self.awake
                             else vc.VehicleSleepStatus_E.VEHICLE_SLEEP_STATUS_ASLEEP)  # fmt: skip
        s.closureStatuses.chargePort = vc.ClosureState_E.CLOSURESTATE_OPEN
        return s

    async def wake_up(self, wait: bool = False, timeout: float = 30.0) -> None:
        from tesla_fleet_api.exceptions import BluetoothTimeout

        self.said.append(("wake", wait, timeout))
        if not self.wakes:
            raise BluetoothTimeout()
        self.awake = True

    async def charge_state(self) -> Any:
        from tesla_fleet_api.exceptions import BluetoothTimeout
        from tesla_protocol.command import vehicle_pb2

        self.said.append("charge")
        if not self.awake:
            raise BluetoothTimeout()
        cs = vehicle_pb2.ChargeState(battery_level=61)
        cs.charging_state.Stopped.SetInParent()
        return cs


def read_sleepy(monkeypatch: pytest.MonkeyPatch, car: SleepyCar, wake: bool) -> dict[str, Any]:
    import asyncio

    monkeypatch.setattr(bluetooth, "_talk", lambda vin, key, then, wake, hold=None: then(car))
    monkeypatch.setattr(bluetooth, "_converse", lambda make: asyncio.run(make()))
    return bluetooth._read_now(VIN, "key", True, wake, True)


def test_a_read_that_may_wake_the_car_wakes_it_before_asking_for_its_charge(monkeypatch: pytest.MonkeyPatch) -> None:
    car = SleepyCar()
    out = read_sleepy(monkeypatch, car, wake=True)
    assert car.said == [("wake", True, bluetooth.WAKE_SECONDS), "charge"]
    assert out["woke"] and not out["asleep"] and out["charge_state"]["battery_level"] == 61
    assert out["charge_state"]["charging_state"] == "Stopped" and not out.get("wake_failed")
    # It won't wake: its charge isn't asked for (it would only time out), and it's left asleep for a while.
    car = SleepyCar(wakes=False)
    out = read_sleepy(monkeypatch, car, wake=True)
    assert car.said == [("wake", True, bluetooth.WAKE_SECONDS)] and out["wake_failed"] and out["asleep"]
    # Not to be woken: left asleep, nothing asked of it.
    car = SleepyCar()
    out = read_sleepy(monkeypatch, car, wake=False)
    assert car.said == [] and out["asleep"] and out["charge_state"] is None and not out.get("woke")


def test_a_held_link_wakes_the_car_for_a_command_even_if_a_read_made_it_without(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = bluetooth.new_key()
    car = SimpleNamespace(client=SimpleNamespace(is_connected=True), wake_if_asleep=False)  # made by a quiet read
    monkeypatch.setattr(bluetooth, "_HELD", {VIN: (key, car)})
    seen: list[bool] = []

    async def then(c: Any) -> dict[str, Any]:
        seen.append(c.wake_if_asleep)
        return {}

    bluetooth._run(lambda: bluetooth._talk(VIN, key, then, wake=True))
    bluetooth._run(lambda: bluetooth._talk(VIN, key, then, wake=False))
    assert seen == [True, False]


def test_a_car_that_wakes_is_started_without_waiting_out_failed_tries(ble: TeslaService, radio: FakeRadio,
                                                                      live: FakeLive, clock: Clock) -> None:  # fmt: skip
    # Starts failed while it slept: tried again only after a while. Woken from the Tesla app, it's tried at once.
    ble._remember(VIN, Memory(failures=4, failed_at=int(clock())))
    minutes(ble, live, clock, 5, grid=500)
    assert ble.status()["vehicles"][0]["state"]["asleep"] and ble._memory(VIN).failures == 4
    radio.asleep = False
    minutes(ble, live, clock, 5, grid=500)
    assert ble._memory(VIN).failures == 0


def test_a_command_that_doesnt_wake_the_car_says_so() -> None:
    from tesla_fleet_api.exceptions import BluetoothCommandFailed

    async def asleep() -> None:
        bluetooth._step("waking it first")
        raise BluetoothCommandFailed()

    with pytest.raises(TeslaError) as e:
        bluetooth._converse(asleep)
    assert str(e.value).startswith("The car is asleep and didn't wake up in time for the dashboard's key")


def test_after_a_command_the_car_keeps_what_was_read_until_its_read_again(ble: TeslaService, radio: FakeRadio,
                                                                           live: FakeLive, clock: Clock) -> None:  # fmt: skip
    ble.command(VIN, {"action": "amps", "amps": 7})
    radio.asleep, radio.wakes = True, False  # it's gone back to sleep before the next read, and won't wake
    radio.asked.clear()
    minutes(ble, live, clock, 2, grid=500)
    v = ble.status()["vehicles"][0]
    # Still its level and what it's set to, not blank: and it was read again without waking it.
    assert v["state"]["soc"] is not None and v["state"]["amps"] == 7 and v["state"]["plugged"] is True
    assert radio.asked and not any(wake for _, wake in radio.asked)


@pytest.mark.parametrize("provider", ["tessie", "bluetooth"])
def test_a_car_charging_at_home_is_read_as_often_as_it_can_be(svc: TeslaService, provider: str, tessie: FakeTessie,
                                                              live: FakeLive, clock: Clock) -> None:  # fmt: skip
    connect(svc, provider)
    tessie.charge(charging_state="Charging", charger_actual_current=8, charge_current_request=8, charger_power=5)
    live.reading(grid=0)
    clock.t += POLL_IDLE
    svc.tick()
    assert svc.status()["next_read"] == int(clock()) + POLL_CHARGING[provider]
    # Not charging: back to every five minutes.
    tessie.charge(charging_state="Stopped")
    clock.t += POLL_CHARGING[provider]
    svc.tick()
    assert svc.status()["next_read"] == int(clock()) + POLL_IDLE


def test_at_night_the_car_is_only_checked_now_and_then_and_never_woken(ble: TeslaService, radio: FakeRadio,
                                                                       live: FakeLive, clock: Clock) -> None:  # fmt: skip
    from app.features.tesla.service import POLL_NIGHT

    clock.t += 4 * 3600  # 10 at night in Brisbane
    ble._bluetooth._charge.clear()  # type: ignore[union-attr]  # just started: its charge isn't known
    radio.asked.clear()
    minutes(ble, live, clock, 120, grid=500)
    # Checked whether it's asleep every half hour, never woken, and its charge not read.
    assert 3 <= len(radio.asked) <= 5 and not any(wake for _, wake in radio.asked)
    assert radio.asleep and ble.history.wakes(VIN, 0, 2**40) == []
    assert ble.status()["next_read"] - int(clock()) <= POLL_NIGHT
    # Woken from the EV page, it's read, and says so.
    d = ble.refresh_details(VIN, True)
    assert d["asleep"] is False and [w["reason"] for w in ble.history.wakes(VIN, 0, 2**40)] == ["refresh"]


def test_at_night_a_car_charging_at_home_is_still_read_often(ble: TeslaService, tessie: FakeTessie, radio: FakeRadio,
                                                              live: FakeLive, clock: Clock) -> None:  # fmt: skip
    clock.t += 4 * 3600
    ble.configure(VIN, {"mode": "off"})  # charging by hand (or on the car's own schedule): the dashboard leaves it be
    radio.asleep = False
    tessie.charge(charging_state="Charging", charger_actual_current=16, charge_current_request=16, charger_power=11)
    minutes(ble, live, clock, 31, grid=11000)  # seen at the next half-hourly check: awake and plugged in, so read
    assert ble.status()["vehicles"][0]["follow"] == "active"
    assert ble.status()["next_read"] - int(clock()) <= POLL_CHARGING["bluetooth"]


def test_a_car_thats_away_is_listened_for_each_minute_and_never_woken(ble: TeslaService, tessie: FakeTessie,
                                                                     radio: FakeRadio, live: FakeLive,
                                                                     clock: Clock) -> None:  # fmt: skip
    clock.t += 4 * 3600  # 10 at night: a car at home is only checked every half hour
    leave(tessie)
    minutes(ble, live, clock, 1, grid=500)
    assert ble.status()["vehicles"][0]["state"]["in_range"] is False
    radio.asked.clear()
    minutes(ble, live, clock, 30, grid=500)
    # Listened for each minute, not every half hour, and never woken (nothing reaches a car that isn't heard).
    assert len(radio.asked) == 30 and not any(wake for _, wake in radio.asked)
    assert ble.status()["next_read"] - int(clock()) <= POLL_AWAY
    # Home again: back on the dashboard within the minute, read as any car is at night (awake from the drive, so its
    # charge is read; never woken), then left to the night's pace.
    radio.asleep = False
    come_home(tessie, 50, 1075)
    minutes(ble, live, clock, 1, grid=500)
    state = ble.status()["vehicles"][0]["state"]
    assert state["in_range"] is True and state["soc"] == 50
    assert ble.history.wakes(VIN, 0, 2**40) == []
    assert ble.status()["next_read"] - int(clock()) > POLL_AWAY


def test_listening_for_a_car_thats_away_leaves_the_cars_at_home_be(ble: TeslaService, tessie: FakeTessie,
                                                                   radio: FakeRadio, live: FakeLive,
                                                                   clock: Clock) -> None:  # fmt: skip
    ble.pair(VIN2.lower())
    assert ble.status()["bluetooth"]["pairing"]["step"] == "done"
    read, asked = radio.read, []

    def each_car(vin: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        asked.append(vin)
        if vin == VIN2:  # parked at home, asleep and unplugged
            return {"heard": True, "asleep": True, "port_open": False, "status": {}, "charge_state": None}
        return read(vin, *args, **kwargs)

    radio.read = each_car  # type: ignore[method-assign]
    clock.t += 4 * 3600
    leave(tessie)
    minutes(ble, live, clock, 60, grid=500)
    # The car that's away is listened for each minute; the one at home is still only checked every half hour.
    assert asked.count(VIN) >= 59 and asked.count(VIN2) <= 3


def test_through_tessie_a_car_thats_away_is_read_each_minute_only_while_its_awake(svc: TeslaService,
                                                                                  tessie: FakeTessie, live: FakeLive,
                                                                                  clock: Clock) -> None:  # fmt: skip
    connect(svc, "tessie")
    calls = []
    real = tessie.vehicles
    tessie.vehicles = lambda want=None: calls.append(want) or real(want)  # type: ignore[method-assign]
    leave(tessie)  # driving: awake, and Tessie's copy of it moving
    minutes(svc, live, clock, 6, grid=500)
    calls.clear()
    minutes(svc, live, clock, 10, grid=500)
    assert len(calls) == 10 and svc.status()["next_read"] - int(clock()) <= POLL_AWAY
    # Parked away and asleep: Tessie's copy holds until it wakes, so it's asked no more often than before.
    tessie.state["state"] = "asleep"
    minutes(svc, live, clock, 1, grid=500)
    calls.clear()
    minutes(svc, live, clock, 30, grid=500)
    assert len(calls) <= 30 * 60 // POLL_IDLE + 1


def test_while_asleep_its_level_is_logged_every_half_hour_as_it_holds(ble: TeslaService, radio: FakeRadio,
                                                                      live: FakeLive, clock: Clock) -> None:  # fmt: skip
    clock.t += 4 * 3600  # 10 at night: checked every half hour, never woken
    start = int(clock())
    minutes(ble, live, clock, 180, grid=500)
    points = ble.car_levels(VIN, start, int(clock()) + 1)["points"]
    held = [p for p in points if p.get("asleep")]
    # A point every half hour or so (each night check), at the level it was last read, and never by waking it.
    assert 5 <= len(held) <= 7 and {p["soc"] for p in held} == {points[0]["soc"]}
    assert all(b["t"] - a["t"] >= LEVEL_ASLEEP for a, b in itertools.pairwise(held))
    assert ble.history.wakes(VIN, 0, 2**40) == []


def restarted(svc: TeslaService) -> TeslaService:
    """The same dashboard after a restart (an update, say): a new service on the same database."""
    return TeslaService(
        svc.config, svc.db, svc.live, svc.cars, svc.settings,  # type: ignore[arg-type]
        tessie=svc._tessie, radio=svc.radio, clock=svc.clock, spawn=lambda fn: fn(),
    )  # fmt: skip


def test_after_a_restart_an_asleep_cars_last_reading_still_shows(ble: TeslaService, radio: FakeRadio,
                                                                 live: FakeLive, clock: Clock) -> None:  # fmt: skip
    before = ble.status()["vehicles"][0]["state"]
    clock.t += 4 * 3600  # 10 at night: it's left asleep, not woken to be read
    after = restarted(ble)
    radio.asked.clear()
    minutes(after, live, clock, 2, grid=500)
    state = after.status()["vehicles"][0]["state"]
    assert state["asleep"] is True and radio.asked and not any(wake for _, wake in radio.asked)
    assert (state["soc"], state["limit"], state["amps"], state["as_of"]) == (
        before["soc"], before["limit"], before["amps"], before["as_of"])  # fmt: skip


def test_without_a_kept_reading_the_level_last_logged_shows(ble: TeslaService, live: FakeLive, clock: Clock) -> None:
    soc = ble.status()["vehicles"][0]["state"]["soc"]
    ble._put("tesla_charge", None)  # kept from before this version: only the chart's levels
    clock.t += 4 * 3600
    after = restarted(ble)
    minutes(after, live, clock, 2, grid=500)
    state = after.status()["vehicles"][0]["state"]
    assert state["asleep"] is True and state["soc"] == soc and state["as_of"] is not None


def test_after_a_restart_the_last_reading_shows_even_if_the_car_isnt_heard(ble: TeslaService, radio: FakeRadio,
                                                                           live: FakeLive, clock: Clock) -> None:  # fmt: skip
    soc = ble.status()["vehicles"][0]["state"]["soc"]
    radio.fail = TeslaError("The car didn't answer over Bluetooth in time.")
    after = restarted(ble)
    minutes(after, live, clock, 2, grid=500)
    status = after.status()
    assert status["error"] and status["vehicles"][0]["state"]["soc"] == soc


def test_after_a_first_restart_the_logged_level_shows_even_if_the_car_isnt_heard(ble: TeslaService, radio: FakeRadio,
                                                                                live: FakeLive, clock: Clock) -> None:  # fmt: skip
    soc = ble.status()["vehicles"][0]["state"]["soc"]
    ble._put("tesla_charge", None)  # kept from before this version: only the chart's levels
    radio.fail = TeslaError("The car didn't answer over Bluetooth in time.")
    after = restarted(ble)
    minutes(after, live, clock, 2, grid=500)
    assert after.status()["vehicles"][0]["state"]["soc"] == soc


def test_a_busy_car_is_not_tried_again_and_the_error_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    # Heard well, but connecting waited its full time: the car's taking no more connections (phones with its key
    # near it). Trying again at once won't help, so it isn't, and the error says what's going on.
    import logging

    import bleak
    import tesla_fleet_api.tesla.bluetooth as tb
    from bleak.exc import BleakError
    from tesla_fleet_api.exceptions import BluetoothTransportError

    retry_log = logging.getLogger("bleak_retry_connector")
    connects: list[int] = []

    class Scanner:
        def __init__(self, hear: Any) -> None:
            self.hear = hear

        async def start(self) -> None:
            dev = SimpleNamespace(name=None, details={"path": "/org/bluez/hci0/dev_30", "props": {}})
            self.hear(dev, SimpleNamespace(local_name=bluetooth.ble_name(VIN), rssi=-62))

        async def stop(self) -> None: ...

    class Car:
        client = None

        async def connect(self) -> None:
            connects.append(1)
            retry_log.debug("%s - %s: Timed out trying to connect (attempt: %s)", VIN, "30:AF", 1)
            retry_log.debug("%s - %s: Failed to connect: %s, device_missing: %s, backing off: %s (attempt: %s)",
                            VIN, "30:AF", "device 'dev_30' not found", True, 4.0, 2)  # fmt: skip
            raise BluetoothTransportError() from BleakError("device 'dev_30' not found")

        async def disconnect(self) -> None: ...

    monkeypatch.setattr(bleak, "BleakScanner", Scanner)
    monkeypatch.setattr(
        tb, "TeslaBluetooth", lambda: SimpleNamespace(vehicles=SimpleNamespace(create=lambda *a, **k: Car()))
    )
    pauses: list[float] = []

    async def then(c: Any) -> None: ...

    with pytest.raises(TeslaError) as e:
        bluetooth._converse(lambda: bluetooth._talk(VIN, bluetooth.new_key(), then, wake=False), pauses.append)
    assert e.value.busy and str(e.value) == bluetooth.BUSY_MESSAGE
    assert connects == [1] and pauses == []  # once: a busy car won't take the next try either
    assert TeslaError("x", busy=True).__reduce__()[1][-1] is True  # survives a process of its own (a Mac)


def test_a_car_that_wont_connect_is_forgotten_by_bluez_before_trying_again(monkeypatch: pytest.MonkeyPatch) -> None:
    # The car took the connection and dropped it as its services were looked up: BlueZ's record of it is stale
    # (its services from before a software update, say). It's forgotten before the next try, which finds it afresh.
    import bleak
    import tesla_fleet_api.tesla.bluetooth as tb
    from bleak.exc import BleakError
    from tesla_fleet_api.exceptions import BluetoothTransportError

    path = "/org/bluez/hci0/dev_30_AF_7E_F2_62_7E"
    said: list[str] = []
    stale = [True]  # the first connect fails

    class Scanner:
        def __init__(self, hear: Any) -> None:
            self.hear = hear

        async def start(self) -> None:
            dev = SimpleNamespace(name=None, details={"path": path, "props": {}})
            self.hear(dev, SimpleNamespace(local_name=bluetooth.ble_name(VIN), rssi=-70))

        async def stop(self) -> None: ...

    class Car:
        client = None

        async def connect(self) -> None:
            said.append("connect")
            if stale:
                stale.pop()
                raise BluetoothTransportError() from BleakError("failed to discover services, device disconnected")

        async def disconnect(self) -> None: ...

    async def forget(p: str) -> None:
        said.append(f"forget {p}")

    monkeypatch.setattr(bleak, "BleakScanner", Scanner)
    monkeypatch.setattr(
        tb, "TeslaBluetooth", lambda: SimpleNamespace(vehicles=SimpleNamespace(create=lambda *a, **k: Car()))
    )
    monkeypatch.setattr(bluetooth, "_forget", forget)
    key = bluetooth.new_key()

    async def then(c: Any) -> str:
        return "read"

    assert bluetooth._converse(lambda: bluetooth._talk(VIN, key, then, wake=False), lambda _: None) == "read"
    assert said == ["connect", f"forget {path}", "connect"]

    # Connected, but it went wrong while talking: BlueZ's record isn't why, so it's kept.
    said.clear()

    async def drops(c: Any) -> str:
        bluetooth._step("reading the charge")
        raise BluetoothTransportError() from BleakError("disconnected")

    with pytest.raises(TeslaError):
        bluetooth._converse(lambda: bluetooth._talk(VIN, key, drops, wake=False), lambda _: None)
    assert not any(s.startswith("forget") for s in said)


def test_forgetting_the_car_has_bluez_remove_it(monkeypatch: pytest.MonkeyPatch) -> None:
    # As `bluetoothctl remove` does: any connection BlueZ holds to it let go, and its record removed from the adapter.
    import asyncio
    import sys

    import bleak_retry_connector
    import bleak_retry_connector.bleak_manager as manager_module
    from bleak_retry_connector import const

    path = "/org/bluez/hci1/dev_30_AF_7E_F2_62_7E"
    calls: list[Any] = []

    class Message:
        def __init__(self, **kw: Any) -> None:
            self.kw = kw

    class Bus:
        async def call(self, m: Message) -> Any:
            calls.append(m.kw)
            return SimpleNamespace(message_type="return")

    async def stale(address: str) -> None:
        calls.append(("stale", address))

    async def manager() -> Any:
        return SimpleNamespace(_bus=Bus())

    monkeypatch.setitem(sys.modules, "dbus_fast", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "dbus_fast.message", SimpleNamespace(Message=Message))
    monkeypatch.setitem(sys.modules, "dbus_fast.constants", SimpleNamespace(MessageType=SimpleNamespace(ERROR="error")))
    monkeypatch.setattr(bleak_retry_connector, "close_stale_connections_by_address", stale)
    monkeypatch.setattr(manager_module, "get_global_bluez_manager_with_timeout", manager)
    monkeypatch.setattr(const, "IS_LINUX", True)

    asyncio.run(bluetooth._forget(path))
    assert calls == [
        ("stale", "30:AF:7E:F2:62:7E"),
        {"destination": "org.bluez", "path": "/org/bluez/hci1", "interface": "org.bluez.Adapter1",
         "member": "RemoveDevice", "signature": "o", "body": [path]},
    ]  # fmt: skip

    # Off Linux (no BlueZ), or with no record to go on: nothing.
    calls.clear()
    asyncio.run(bluetooth._forget("hci0"))
    monkeypatch.setattr(const, "IS_LINUX", False)
    asyncio.run(bluetooth._forget(path))
    assert calls == []

    # BlueZ going wrong doesn't raise: what went wrong connecting is what's said.
    monkeypatch.setattr(const, "IS_LINUX", True)

    async def broken(address: str) -> None:
        raise OSError("no D-Bus")

    monkeypatch.setattr(bleak_retry_connector, "close_stale_connections_by_address", broken)
    asyncio.run(bluetooth._forget(path))


def test_the_link_is_held_open_while_the_car_is_plugged_in_by_day(monkeypatch: pytest.MonkeyPatch) -> None:
    import bleak
    import tesla_fleet_api.tesla.bluetooth as tb

    said: list[str] = []
    made: list[dict[str, Any]] = []

    class Scanner:
        def __init__(self, hear: Any) -> None:
            self.hear = hear

        async def start(self) -> None:
            said.append("scan")
            self.hear(SimpleNamespace(name=None), SimpleNamespace(local_name=bluetooth.ble_name(VIN), rssi=-60))

        async def stop(self) -> None:
            said.append("stop")

    class Car:
        def __init__(self) -> None:
            self.client = SimpleNamespace(is_connected=False)

        async def connect(self) -> None:
            said.append("connect")
            self.client.is_connected = True

        async def disconnect(self) -> None:
            said.append("disconnect")
            self.client.is_connected = False

    def create(*a: Any, **k: Any) -> Car:
        made.append(k)
        return Car()

    monkeypatch.setattr(bleak, "BleakScanner", Scanner)
    monkeypatch.setattr(tb, "TeslaBluetooth", lambda: SimpleNamespace(vehicles=SimpleNamespace(create=create)))
    monkeypatch.setattr(bluetooth, "_HELD", {})
    key = bluetooth.new_key()

    async def plugged(c: Any) -> dict[str, Any]:
        said.append("talk")
        return {"heard": True, "port_open": True}

    async def unplugged(c: Any) -> dict[str, Any]:
        said.append("talk")
        return {"heard": True, "port_open": False}

    talk = bluetooth._talk

    def have(then: Any, hold: bool | None) -> Any:
        keep = None if hold is None else (lambda out: bool(hold) and out.get("port_open") is not False)
        return bluetooth._run(lambda: talk(VIN, key, then, wake=False, hold=keep))

    # Plugged in, held: found, connected (with the keepalive), read, and kept: no hanging up, and the scan's stopped.
    out = have(plugged, True)
    assert out["held"] and bluetooth.linked(VIN) and made[-1]["keepalive_interval"] == bluetooth.KEEPALIVE_SECONDS
    assert said == ["scan", "connect", "talk", "stop"]
    # The next read talks over it: no finding, no connecting. A command (hold None) does too, and leaves it held.
    said.clear()
    assert have(plugged, True)["held"] and said == ["talk"]
    assert have(lambda c: plugged(c), None)["held"] and said == ["talk", "talk"] and bluetooth.linked(VIN)
    # Unplugged: hung up after the read, so the car can sleep in peace.
    said.clear()
    assert not have(unplugged, True).get("held") and said == ["talk", "disconnect"] and not bluetooth.linked(VIN)
    # Held, then the car let go of it (idle too long): found and connected afresh.
    said.clear()
    have(plugged, True)
    bluetooth._HELD[VIN][1].client.is_connected = False
    said.clear()
    assert have(plugged, True)["held"] and said == ["disconnect", "scan", "connect", "talk", "stop"]
    # Not to be held (night): hung up as before.
    said.clear()
    assert not have(plugged, False).get("held") and said == ["talk", "disconnect"]
    said.clear()
    have(plugged, None)
    assert said == ["scan", "connect", "talk", "disconnect", "stop"] and made[-1]["keepalive_interval"] is None


def test_the_client_asks_for_the_link_to_be_held_by_day_while_plugged_in() -> None:
    clock = Clock()
    plugged = last_state(charging_state="Stopped")["charge_state"]
    radio = ScriptedRadio(
        {"heard": True, "asleep": False, "port_open": True, "charge_state": plugged, "held": True},
        {"heard": True, "asleep": True, "port_open": True, "charge_state": None, "held": True},
        {"heard": True, "asleep": True, "port_open": True, "charge_state": None},
        {
            "heard": True,
            "asleep": False,
            "port_open": False,
            "charge_state": {**plugged, "charging_state": "Disconnected"},
        },
        {"heard": True, "asleep": True, "port_open": False, "charge_state": None},
    )
    client = BluetoothClient("key", lambda: [VIN], radio, clock)  # type: ignore[arg-type]
    assert client.vehicles({VIN: "ready"})[0]["linked"]  # nothing known yet: held, and it was
    clock.t += 60
    assert client.vehicles({VIN: "quiet"})[0]["linked"]  # plugged in, by day: held
    clock.t += 60
    assert not client.vehicles({VIN: "night"})[0]["linked"]  # at night: let go
    clock.t += 60
    client.vehicles({VIN: "active"})  # read: unplugged
    clock.t += 60
    client.vehicles({VIN: "quiet"})
    assert radio.holds == [True, True, False, True, False]  # unplugged: not asked to hold any more


def test_reads_ease_off_while_the_car_is_busy_and_the_page_says_why(ble: TeslaService, radio: FakeRadio,
                                                                     live: FakeLive, clock: Clock) -> None:  # fmt: skip
    radio.fail = TeslaError(bluetooth.BUSY_MESSAGE, busy=True)
    waits = []
    for _ in range(4):
        ble._next_read = 0
        ble.read()
        waits.append(ble.status()["next_read"] - int(clock.t))
    status = ble.status()
    assert waits == [120, 300, 600, 600] and status["error"] == bluetooth.BUSY_MESSAGE
    assert status["error_kind"] == "busy"
    assert [e["kind"] for e in ble.log(1)] == ["error"] and "taking no more connections" in ble.log(1)[0]["text"]
    # Through: back to normal, and the page's told.
    radio.fail = None
    ble._next_read = 0
    ble.read()
    status = ble.status()
    assert status["error"] is None and status["error_kind"] is None
    assert ble.log(1)[0]["text"] == "Reached over Bluetooth again"
    # Any other failure: tried again in a minute, as before.
    radio.fail = TeslaError("The car didn't answer over Bluetooth in time.")
    ble._next_read = 0
    ble.read()
    assert ble.status()["next_read"] - int(clock.t) == 60 and ble.status()["error_kind"] is None


def test_the_days_chart_has_what_the_car_drew_and_what_the_dashboard_did(ble: TeslaService, radio: FakeRadio,
                                                                          live: FakeLive, clock: Clock) -> None:  # fmt: skip
    start = int(clock.t) // 86400 * 86400
    ble.history.add_energy(VIN, clock.t, 300.0, 100.0)  # 300 Wh in five minutes: 3.6 kW, a third from the grid
    ble.history.add_energy(VIN, clock.t + 300, 150.0, 0.0)
    ble._note(VIN, "Started charging at 5 A: enough spare solar", "solar")
    day = ble.car_levels(VIN, start, start + 86400)
    assert day["power"] == [{"t": history.rollup(clock.t), "w": 3600, "grid_w": 1200},
                            {"t": history.rollup(clock.t) + 300, "w": 1800, "grid_w": 0}]  # fmt: skip
    assert day["events"][-1]["text"] == "Started charging at 5 A: enough spare solar"
    assert day["events"][-1]["kind"] == "solar" and day["events"][-1]["ts"] == int(clock.t)
    assert all(e["ts"] >= start for e in day["events"]) and day["events"] == sorted(
        day["events"], key=lambda e: e["ts"]
    )
    # Kept for good, beyond the latest activity's few hundred.
    ble._put("tesla_log", None)
    assert ble.car_levels(VIN, start, start + 86400)["events"][-1]["text"].startswith("Started charging")
    assert ble.log(1) == []


def test_the_spare_power_shows_without_waiting_a_turn_of_the_loop(svc: TeslaService, tessie: FakeTessie,
                                                                   live: FakeLive, clock: Clock) -> None:  # fmt: skip
    connect(svc, "tessie")
    svc.configure(VIN, {"mode": "off"})
    svc.cars.update(svc.status()["vehicles"][0]["car"], {"car_phases": 3, "car_min_amps": 5, "car_amps": 16})
    tessie.state["charge_state"].update(charging_state="Stopped")
    live.reading(grid=-4000)
    clock.t += 1
    svc.tick()
    assert svc.status()["vehicles"][0]["spare_w"] is None  # manual: not worked out
    # Switched to solar: the page's told at once what's spare, from the latest reading, not a turn of the loop later.
    status = svc.configure(VIN, {"mode": "solar", "first": "car"})
    assert status["vehicles"][0]["spare_w"] == 4000
    # And changing who gets the sun first starts the average afresh, with a figure straight away too.
    assert svc.configure(VIN, {"first": "battery"})["vehicles"][0]["spare_w"] is not None


def test_failed_reads_are_spaced_out_even_while_the_car_is_followed_closely(ble: TeslaService, radio: FakeRadio,
                                                                            tessie: FakeTessie, live: FakeLive,
                                                                            clock: Clock) -> None:  # fmt: skip
    # Charging at home: followed closely, read every 15 s. Then it stops answering its charge.
    radio.asleep = False
    tessie.state["charge_state"].update(charging_state="Charging", charger_actual_current=8)
    ble._next_read = 0
    ble.read()
    assert ble.status()["vehicles"][0]["follow"] == "active"
    radio.fail = TeslaError("The car didn't answer over Bluetooth in time while reading its charge.")
    waits = []
    for _ in range(4):
        clock.t += 1
        ble._next_read = 0
        ble.read()
        ble.tick()  # would otherwise bring the next read forward to the 15 s of a car charging at home
        waits.append(ble.status()["next_read"] - int(clock.t))
    assert waits == [60, 120, 300, 300]
    # A command from the page still goes (the car takes commands), but doesn't bring the read forward either.
    ble.command(VIN, {"action": "amps", "amps": 6})
    assert ble.status()["vehicles"][0]["state"]["amps"] == 6
    assert ble.status()["next_read"] - int(clock.t) == 300
    # Answering again: back to the usual pace at once.
    radio.fail = None
    clock.t += 1
    ble._next_read = 0
    ble.read()
    ble.tick()
    assert ble.status()["error"] is None and ble._retry_at == 0
    assert ble.status()["vehicles"][0]["hold"]  # (the command from the page put it on hold: read every five minutes)
    assert ble.status()["next_read"] - int(clock.t) <= POLL_IDLE


def test_without_the_houses_location_the_car_is_still_read(
    db: Database, config: Config, tessie: FakeTessie, radio: FakeRadio, live: FakeLive, clock: Clock
) -> None:
    """Before the location's chosen, a car's read and shown as ever; it just can't be told it's home from where it is."""
    config = dataclasses.replace(config, latitude=None, longitude=None)
    settings = SettingsStore(db, config)
    settings.load()
    svc = TeslaService(
        config, db, live, CarService(db), settings,  # type: ignore[arg-type]
        tessie=lambda _: tessie, radio=radio, clock=clock, spawn=lambda fn: fn(),  # type: ignore[arg-type]
    )  # fmt: skip
    status = connect(svc, "tessie")
    assert status["home"] is None and status["error"] is None
    assert status["vehicles"][0]["state"]["soc"] is not None
    assert svc._states[VIN].at_home is None
    clock.t = time.mktime((2026, 10, 10, 23, 0, 0, 0, 0, -1))
    assert svc._night()  # the night's taken as 7 pm to 6 am


def test_wakes_are_kept_as_long_as_levels(db: Database) -> None:
    h = history.History(db)
    h.add_wake(VIN, 1_000, "first")
    h.add_wake("OTHERVIN", 1_000, "first")
    h.add_wake(VIN, 1_000 + history.LEVELS_KEPT + 60, "solar")  # 90 days on: the first goes
    assert [w["reason"] for w in h.wakes(VIN, 0, 2**40)] == ["solar"]
    assert [w["reason"] for w in h.wakes("OTHERVIN", 0, 2**40)] == ["first"]  # each car's own


def test_a_paint_chosen_is_drawn_until_its_cleared(svc: TeslaService) -> None:
    connect(svc, "bluetooth")
    assert svc.status()["vehicles"][0]["colour"] is None  # Bluetooth doesn't say
    assert svc.configure(VIN, {"paint": "#1F3F78"})["vehicles"][0]["colour"] == "#1f3f78"
    with pytest.raises(TeslaSetupError):
        svc.configure(VIN, {"paint": "blue"})
    assert svc.configure(VIN, {"paint": None})["vehicles"][0]["colour"] is None


class Told:
    """Stands in for the Notifier: what the car's charging notifications said."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, str]] = []

    def event(self, rule: str, title: str, body: str, now: float | None = None) -> None:
        self.events.append((rule, title, body))

    def rule_values(self, rule: str) -> dict[str, float]:
        return {"minutes": 10}


def test_a_solar_charge_is_told_when_it_starts_and_once_it_has_stayed_stopped(
    db: Database, config: Config, tessie: FakeTessie, radio: FakeRadio, live: FakeLive, clock: Clock
) -> None:
    told = Told()
    tessie.clock = clock
    settings = SettingsStore(db, config)
    settings.load()
    settings.save({"latitude": HOME[0], "longitude": HOME[1]})
    svc = TeslaService(
        config, db, live, CarService(db), settings,  # type: ignore[arg-type]
        tessie=lambda _: tessie, radio=radio, clock=clock, spawn=lambda fn: fn(), notifier=told,  # type: ignore[arg-type]
    )  # fmt: skip
    connect(svc, "tessie")
    svc.cars.update(svc.status()["vehicles"][0]["car"], {"car_phases": 3, "car_min_amps": 5, "car_amps": 16})
    svc.configure(VIN, {"mode": "solar"})
    minutes(svc, live, clock, 6, spare=5000)
    [(rule, title, body)] = told.events
    assert rule == "ev_charge_started" and title.endswith(" is charging")
    assert body.startswith("Started at 50%") and "from spare solar" in body
    minutes(svc, live, clock, 8, spare=-2000)  # clouds: the dashboard stops it
    assert tessie.commands[-1] == ("stop_charging", {})
    assert len(told.events) == 1  # not yet: it may start again when the sun's back
    minutes(svc, live, clock, 11, spare=-2000)
    rule, title, body = told.events[-1]
    assert rule == "ev_charge_stopped" and "stopped charging at 50%" in title
    assert body.startswith("Not enough spare solar. Charged 50% → 50%, ") and "kWh" in body
