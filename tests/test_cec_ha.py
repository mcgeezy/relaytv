# SPDX-License-Identifier: GPL-3.0-only
"""Run with Home Assistant Core 2026.7.2 installed for offline package tests."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "docs/home-assistant/relaytv_cec.yaml"
STATUS_URL = "http://relaytv.invalid:8787/tv/status"
COMMAND_URL = "http://relaytv.invalid:8787/tv/command"
AUTHORIZATION = "Bearer offline-test-token"
POWER = "sensor.relaytv_tv_power"
INPUT = "sensor.relaytv_tv_active_input"


@pytest.mark.parametrize("use_token", [True, False])
def test_home_assistant_cec_package(tmp_path, monkeypatch, use_token):
    pytest.importorskip("homeassistant")
    asyncio.run(_exercise_package(tmp_path, monkeypatch, use_token))


async def _exercise_package(tmp_path, monkeypatch, use_token):
    import aiohttp
    from multidict import CIMultiDict

    from homeassistant import bootstrap, config_entries, loader
    from homeassistant.components import rest_command
    from homeassistant.components.rest import data as rest_data
    from homeassistant.components.rest.const import COORDINATOR, REST_DATA
    from homeassistant.config import merge_packages_config
    from homeassistant.core import HomeAssistant
    from homeassistant.components.trace.const import DATA_TRACE
    from homeassistant.setup import async_setup_component
    from homeassistant.util.yaml import Secrets, load_yaml_dict

    package = PACKAGE.read_text()
    secrets = f"relaytv_cec_status_url: {STATUS_URL}\nrelaytv_cec_command_url: {COMMAND_URL}\n"
    if use_token:
        secrets += f"relaytv_cec_authorization: {AUTHORIZATION}\n"
    else:
        package = package.replace(
            "    headers:\n      Authorization: !secret relaytv_cec_authorization\n", ""
        )
    (tmp_path / "secrets.yaml").write_text(secrets)
    (tmp_path / "relaytv_cec.yaml").write_text(package)
    config_file = tmp_path / "configuration.yaml"
    config_file.write_text(
        "homeassistant:\n  packages:\n    relaytv_cec: !include relaytv_cec.yaml\n"
    )
    config = load_yaml_dict(str(config_file), Secrets(str(tmp_path)))

    report = {
        "tv_power_state": "standby",
        "tv_power_fresh": True,
        "active_source_phys_addr": "2300",
        "active_source_fresh": True,
    }
    status_body = json.dumps(report)
    command_response = None
    posts = []
    reads = []

    # Intercept the HTTP transport underneath both HA integrations.
    async def request(_session, method, url, **kwargs):
        url = str(url)
        if method.upper() == "GET":
            assert url == STATUS_URL
            assert not kwargs.get("headers")
            reads.append(url)
            if status_body is None:
                raise aiohttp.ClientConnectionError("simulated disconnect")
            status, body = 200, status_body
        else:
            assert (method.upper(), url) == ("POST", COMMAND_URL)
            assert kwargs["headers"].get("Authorization") == (AUTHORIZATION if use_token else None)
            assert kwargs["headers"]["Content-Type"] == "application/json"
            payload = json.loads(kwargs["data"])
            posts.append(payload)
            status, content = command_response or (200, {"ok": True, "action": payload["action"]})
            body = json.dumps(content)
        response = MagicMock(
            status=status,
            url=url,
            headers=CIMultiDict({"Content-Type": "application/json"}),
            content_type="application/json",
            charset="utf-8",
            text=AsyncMock(return_value=body),
            json=AsyncMock(side_effect=lambda: json.loads(body)),
            wait_for_close=AsyncMock(),
        )
        response.__aenter__.return_value = response
        return response

    monkeypatch.setattr(aiohttp.ClientSession, "_request", request)

    session = aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())
    )
    monkeypatch.setattr(rest_data, "async_get_clientsession", lambda *args, **kwargs: session)
    monkeypatch.setattr(rest_command, "async_get_clientsession", lambda *args, **kwargs: session)
    hass = HomeAssistant(str(tmp_path))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    try:
        await merge_packages_config(hass, config, config["homeassistant"]["packages"])
        hass.config_entries = config_entries.ConfigEntries(hass, config)
        assert await bootstrap.async_load_base_functionality(hass)
        for domain in ("rest", "rest_command", "script", "template"):
            assert await async_setup_component(hass, domain, config), domain
        await hass.async_block_till_done()
        coordinator = hass.data["rest"][REST_DATA][0][COORDINATOR]

        def states():
            return hass.states.get(POWER).state, hass.states.get(INPUT).state

        async def refresh(body):
            nonlocal status_body
            status_body = body
            await coordinator.async_refresh()
            await hass.async_block_till_done()

        async def press(button):
            await hass.services.async_call(
                "button", "press", {"entity_id": f"button.relaytv_tv_{button}"}, blocking=True
            )

        assert reads == [STATUS_URL]
        assert states() == ("standby", "HDMI 2")
        await press("power_on")
        await press("standby")
        for port in range(1, 5):
            await press(f"select_hdmi_{port}")
        assert posts == [
            {"action": "wake"},
            {"action": "standby"},
            *[{"action": "select_input", "physical_address": f"{port}000"} for port in range(1, 5)],
        ]
        assert reads == [STATUS_URL]
        assert states() == ("standby", "HDMI 2")

        for command_response in (
            (409, {"detail": "cec_monitor_disabled"}),
            (503, {"detail": "cec_controller_unavailable"}),
            (503, {"ok": True}),
            (200, {"ok": False}),
            (200, []),
        ):
            await press("power_on")
            runs = hass.data[DATA_TRACE]["script.relaytv_cec_send"].runs
            trace = next(reversed(runs.values())).as_extended_dict()
            assert trace["script_execution"] == "aborted"
            response = next(
                step["changed_variables"]["response"]
                for steps in trace["trace"].values()
                for step in steps
                if "response" in step.get("changed_variables", {})
            )
            assert (response["status"], response["content"]) == command_response
            assert states() == ("standby", "HDMI 2")

        report["tv_power_state"] = "on"
        await refresh(json.dumps(report))
        assert states() == ("on", "HDMI 2")
        await refresh(json.dumps(dict(report, tv_power_fresh=False)))
        assert states() == ("unknown", "HDMI 2")
        await refresh(json.dumps(dict(report, active_source_fresh=False)))
        assert states() == ("on", "unknown")
        await refresh(json.dumps(dict(report, tv_power_fresh="true", active_source_fresh=1)))
        assert states() == ("unknown", "unknown")
        for path in (None, "ffff", "0000", "1010", "100\n"):
            await refresh(
                json.dumps(dict(report, tv_power_state=None, active_source_phys_addr=path))
            )
            assert states() == ("unknown", "unknown")
        await refresh(
            json.dumps(
                dict(
                    report,
                    tv_power_state="in_transition_on_to_standby",
                    active_source_phys_addr="A100",
                )
            )
        )
        assert states() == ("in_transition_on_to_standby", "HDMI 10")
        await refresh(json.dumps({"tv_power_state": "on", "active_source_phys_addr": "1000"}))
        assert states() == ("unknown", "unknown")
        await refresh("<html>Gateway error</html>")
        assert states() == ("unknown", "unknown")
        command_response = None
        count = len(posts)
        await press("power_on")
        assert posts[count:] == [{"action": "wake"}]
        assert states() == ("unknown", "unknown")
        await refresh(json.dumps(report))
        assert states() == ("on", "HDMI 2")
        await refresh(None)
        assert states() == ("unavailable", "unavailable")
        await refresh(json.dumps(report))
        assert states() == ("on", "HDMI 2")
    finally:
        await hass.async_stop(force=True)
        await session.close()
