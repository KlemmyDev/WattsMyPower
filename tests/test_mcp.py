"""The MCP server at /api/v1/mcp: an API key opens it, and a key only sees and calls the tools for what it may read."""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import Config
from app.features.mcp.tools import TOOLS, ToolInputError, _range, _when
from app.main import create_app
from tests.test_api_keys import another_app, bearer, make
from tests.test_security import ACCOUNT, code_of

URL = "/api/v1/mcp"


@pytest.fixture
def client(config: Config) -> Iterator[TestClient]:
    with TestClient(create_app(replace(config, auth=True), poll=False, serve_dashboard=False)) as c:
        assert c.post("/api/auth/setup", json={**ACCOUNT, "code": code_of(c)}).status_code == 200
        yield c


def key_for(c: TestClient, scopes: Any = ...) -> dict[str, str]:
    key = make(c, "Quill", scopes).json()["key"]
    another_app(c)
    return bearer(key)


def rpc(c: TestClient, h: dict[str, str], method: str, params: Any = None, id_: int = 1) -> Any:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        body["params"] = params
    r = c.post(URL, json=body, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def call(c: TestClient, h: dict[str, str], name: str, arguments: Any = None) -> Any:
    return rpc(c, h, "tools/call", {"name": name, "arguments": arguments or {}})


def test_it_wants_a_key(client: TestClient) -> None:
    another_app(client)
    for headers in ({}, bearer("wmp_nope")):
        r = client.post(URL, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}, headers=headers)
        assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"


def test_the_handshake_as_quill_does_it(client: TestClient) -> None:
    h = key_for(client)
    init = rpc(
        client,
        h,
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "quill", "version": "1"}},
    )
    assert init["id"] == 1
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert init["result"]["serverInfo"]["name"] == "WattsMyPower"
    assert "tools" in init["result"]["capabilities"]
    # The initialized notification has nothing to answer.
    r = client.post(URL, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=h)
    assert r.status_code == 202 and not r.content
    assert rpc(client, h, "ping", id_=7) == {"jsonrpc": "2.0", "id": 7, "result": {}}
    # Nothing to stream, no session to end.
    assert client.get(URL, headers=h).status_code == 405
    assert client.delete(URL, headers=h).status_code == 405


def test_an_older_client_gets_its_own_version_and_an_unknown_one_the_newest(client: TestClient) -> None:
    h = key_for(client)
    assert rpc(client, h, "initialize", {"protocolVersion": "2024-11-05"})["result"]["protocolVersion"] == "2024-11-05"
    assert rpc(client, h, "initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == "2025-06-18"
    r = client.post(URL, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={**h, "MCP-Protocol-Version": "x"})
    assert r.status_code == 400


def test_every_tool_only_reads_so_quill_files_them_under_look(client: TestClient) -> None:
    h = key_for(client, ["live:read", "history:read", "costs:read", "forecast:read", "insights:read", "system:read"])
    tools = rpc(client, h, "tools/list")["result"]["tools"]
    assert {t["name"] for t in tools} == {t.name for t in TOOLS}
    for t in tools:
        assert t["annotations"]["readOnlyHint"] is True and t["annotations"]["destructiveHint"] is False
        assert t["inputSchema"]["type"] == "object" and t["description"]


def test_a_key_only_sees_and_calls_the_tools_it_may_read(client: TestClient) -> None:
    h = key_for(client, ["live:read"])
    names = {t["name"] for t in rpc(client, h, "tools/list")["result"]["tools"]}
    assert names == {"get_status", "get_live_power", "get_today"}
    live = call(client, h, "get_live_power")["result"]
    assert not live.get("isError") and "snapshot" in live["structuredContent"]
    assert not {"system", "app", "ev"} & set(live["structuredContent"]), "those are other permissions"
    assert '"snapshot"' in live["content"][0]["text"]
    today = call(client, h, "get_today")["result"]["structuredContent"]
    assert "live" in today and "costs" not in today, "costs need costs:read"
    for no in ("get_costs", "get_power_history", "get_system"):
        err = call(client, h, no)["error"]
        assert err["code"] == -32602 and "can't use" in err["message"], no
    status = call(client, h, "get_status")["result"]["structuredContent"]
    assert status["key"] == {"name": "Quill", "scopes": ["live:read"]}


def test_the_reading_tools_answer(client: TestClient) -> None:
    h = key_for(client, ["live:read", "history:read", "costs:read", "forecast:read", "insights:read", "system:read"])
    for name, args in (
        ("get_power_history", {"days": 2, "points": 20, "fields": ["pv_power", "battery_soc"]}),
        ("get_daily_totals", {"start": "2026-01-01", "end": "2026-01-31"}),
        ("get_costs", {}),
        ("get_tariff", {}),
        ("get_bills", {}),
        ("get_forecast", {}),
        ("get_insights", {}),
        ("get_system", {}),
    ):
        result = call(client, h, name, args)["result"]
        assert not result.get("isError"), (name, result)
        assert result["content"][0]["type"] == "text"


def test_arguments_it_cant_use_come_back_for_the_assistant_to_fix(client: TestClient) -> None:
    h = key_for(client)
    for args, says in (
        ({"start": "last tuesday"}, "should be a date"),
        ({"points": 5}, "`points`"),
        ({"days": 0}, "`days`"),
        ({"start": "2026-02-01", "end": "2026-01-01"}, "before `end`"),
        ({"fields": "pv_power"}, "`fields`"),
    ):
        result = call(client, h, "get_power_history", args)["result"]
        assert result["isError"] and says in result["content"][0]["text"], args


def test_requests_it_cant_make_sense_of(client: TestClient) -> None:
    h = key_for(client)
    assert rpc(client, h, "resources/list")["error"]["code"] == -32601
    assert call(client, h, "set_battery")["error"]["code"] == -32602
    assert rpc(client, h, "tools/call", {"name": "get_live_power", "arguments": [1]})["error"]["code"] == -32602
    r = client.post(URL, content=b"{not json", headers={**h, "Content-Type": "application/json"})
    assert r.status_code == 400 and r.json()["error"]["code"] == -32700
    r = client.post(URL, json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}], headers=h)
    assert r.status_code == 400 and r.json()["error"]["code"] == -32600


def test_another_website_cant_use_it_from_a_browser(client: TestClient) -> None:
    h = key_for(client)
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert client.post(URL, json=body, headers={**h, "Origin": "http://evil.example"}).status_code == 403
    assert client.post(URL, json=body, headers={**h, "Origin": "http://testserver"}).status_code == 200


def test_dates_are_read_in_the_houses_time_zone() -> None:
    day = int(time.mktime(dt.date(2026, 12, 1).timetuple()))
    assert _when("2026-12-01", "start") == day
    assert _when("2026-12-01", "end", end=True) == int(time.mktime(dt.date(2026, 12, 2).timetuple()))
    assert _when("2026-12-01T06:00", "start") == day + 6 * 3600
    assert _when("2026-12-01T00:00:00+00:00", "start") == 1796083200
    assert _when(1796083200, "start") == _when("1796083200", "start") == 1796083200
    assert _when(None, "start") is None
    with pytest.raises(ToolInputError):
        _when(True, "start")
    start, end = _range({"end": "2026-12-01", "days": 7}, 30)
    assert end - start == 7 * 86400
