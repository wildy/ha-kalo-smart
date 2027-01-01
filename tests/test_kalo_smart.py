"""Tests for the reverse-engineered KALO Smart data model.

The fixtures are the payload shapes the app itself uses in demo mode, so these
tests pin down the mapping from the backend's vocabulary to Home Assistant's.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from aiohttp import ClientResponseError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from homeassistant.components.climate import HVACAction, HVACMode
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.kalo_smart.api import (
    DEFAULT_RETRY_AFTER,
    WRITE_RETRY_DELAYS,
    KaloSmartApiClient,
    KaloSmartAuthError,
    KaloSmartError,
    KaloSmartRateLimitError,
    KaloSmartServerError,
    _parse_retry_after,
    device_eui,
)
from custom_components.kalo_smart.climate import (
    PENDING_TIMEOUT,
    KaloSmartClimate,
    _Pending,
)
from custom_components.kalo_smart.coordinator import (
    KaloSmartCoordinator,
    _first_error,
    build_data,
    resolve_scan_interval,
)

FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "api_payloads.json").read_text())


@pytest.fixture
def data():
    """Build a snapshot the way the coordinator does."""
    return build_data(
        FIXTURES["room_groups"],
        FIXTURES["rooms"],
        FIXTURES["devices"],
        FIXTURES["room_names"],
    )


# -- device addressing ------------------------------------------------------


@pytest.mark.parametrize(
    ("thing_id", "expected"),
    [
        ("io.beyonnex.connect:eui70b3d52dd3002171", "70b3d52dd3002171"),
        ("io.beyonnex.connect:eui", None),
        ("no-eui-here", None),
        (None, None),
    ],
)
def test_device_eui(thing_id, expected):
    """The childLock endpoint wants the bare EUI, not the thingId."""
    assert device_eui(thing_id) == expected


# -- stitching --------------------------------------------------------------


def test_counts(data):
    """Every home, room and device in the feeds is represented."""
    assert len(data.homes) == 1
    assert len(data.rooms) == 3
    assert len(data.devices) == 3


def test_devices_attach_to_their_room(data):
    """Devices are grouped by roomId."""
    assert [d.serial for d in data.rooms["1_badezimmer"].devices] == ["VA0123456789"]
    assert [d.serial for d in data.rooms["2_wohnzimmer"].devices] == ["VA9876543210"]
    # The gateway has no roomId and must not be attached to a room.
    assert data.rooms["3_schlafzimmer"].devices == []


def test_room_name_comes_from_resident_data(data):
    """The rooms feed leaves displayName empty; names live on another service."""
    assert data.rooms["1_badezimmer"].name == "Bad"
    assert data.rooms["2_wohnzimmer"].name == "Wohnzimmer"


def test_room_name_falls_back_to_usage_type(data):
    """A room with no custom name is labelled by what it is used for."""
    assert data.rooms["3_schlafzimmer"].name == "Bedroom"


def test_unknown_room_keeps_its_id_as_name():
    """A room with neither a name nor a known usage type stays identifiable."""
    rooms = [{"id": "weird", "roomGroupId": "x", "usageType": "SAUNA"}]
    built = build_data([], rooms, [], {})
    assert built.rooms["weird"].name == "weird"


def test_rooms_without_id_are_skipped():
    """Malformed entries must not produce entities with no unique id."""
    built = build_data([], [{"usageType": "OFFICE"}], [], {})
    assert built.rooms == {}


# -- mode semantics ---------------------------------------------------------


def test_manual_room(data):
    """Not off and no schedule means a fixed setpoint."""
    room = data.rooms["1_badezimmer"]
    assert not room.is_off
    assert not room.is_schedule_active
    assert room.target_temperature == 22.0
    assert room.min_temp == 6
    assert room.max_temp == 28


def test_scheduled_room(data):
    """IsScheduleActive marks the room as following its schedule."""
    room = data.rooms["2_wohnzimmer"]
    assert room.is_schedule_active
    assert not room.is_off


def test_off_room(data):
    """IsTurnedOff wins over everything else."""
    assert data.rooms["3_schlafzimmer"].is_off


@pytest.mark.parametrize(
    ("status", "heating"),
    [("off", False), ("lew", True), ("warm", True), ("hot", True), ("HOT", True)],
)
def test_radiator_status_means_heating(status, heating):
    """RadiatorStatus is the only signal for whether the valve is open."""
    rooms = [{"id": "r", "roomGroupId": "x", "radiatorStatus": status}]
    assert build_data([], rooms, [], {}).rooms["r"].is_heating is heating


def test_missing_limits_fall_back_to_app_defaults():
    """A room that reports no limits still gets the dial range the app uses."""
    built = build_data([], [{"id": "r", "roomGroupId": "x"}], [], {})
    assert built.rooms["r"].min_temp == 6.0
    assert built.rooms["r"].max_temp == 28.0


# -- window detection -------------------------------------------------------


def test_window_state(data):
    """Open-window state and whether detection is even on are separate flags."""
    assert data.rooms["2_wohnzimmer"].is_window_open
    assert data.rooms["2_wohnzimmer"].is_window_detection_enabled
    assert not data.rooms["3_schlafzimmer"].is_window_detection_enabled


# -- devices ----------------------------------------------------------------


def test_thermostat_telemetry(data):
    """Per-device readings are finer grained than the room average."""
    device = data.devices["io.beyonnex.connect:eui70b3d52dd3002171"]
    assert device.is_thermostat
    assert device.temperature == 22.0
    assert device.target_temperature == 23.0
    assert device.humidity == 56.0
    assert device.battery == 87.0
    assert device.child_lock is False
    assert device.eui == "70b3d52dd3002171"


def test_gateway_reports_no_telemetry(data):
    """Non-thermostats share the feed but carry no readings."""
    gateway = data.devices["io.beyonnex.connect:eui70b3d52dd30021ff"]
    assert not gateway.is_thermostat
    assert gateway.temperature is None
    assert gateway.battery is None
    assert gateway.room_id is None


# -- homes ------------------------------------------------------------------


def test_home_profile(data):
    """The away switch reads the home's profile."""
    home = data.homes["DunderMifflinScranton"]
    assert home.name == "Demo Zuhause"
    assert not home.is_away
    assert home.profile_in_sync


def test_away_profile():
    """PROFILE_APP_AWAY is what the app's away toggle sets."""
    homes = [{"id": "h", "profile": {"name": "PROFILE_APP_AWAY", "isInSync": False}}]
    home = build_data(homes, [], [], {}).homes["h"]
    assert home.is_away
    assert not home.profile_in_sync


def test_home_without_profile_is_not_away():
    """A home that never had a profile set must not read as away."""
    home = build_data([{"id": "h"}], [], [], {}).homes["h"]
    assert home.profile is None
    assert not home.is_away


# -- climate mode mapping ---------------------------------------------------
#
# The climate entity is exercised without Home Assistant's fixtures: the mode
# properties only read coordinator data, so a bare instance with the room id
# set is enough to pin down the mapping.


def _climate(data, room_id):
    """Build a climate entity far enough to read its mode properties."""
    entity = KaloSmartClimate.__new__(KaloSmartClimate)
    entity._room_id = room_id
    entity._pending_temperature = None
    entity._pending_hvac_mode = None
    object.__setattr__(entity, "coordinator", SimpleNamespace(data=data))
    return entity


def test_manual_room_maps_to_heat(data):
    """A fixed setpoint is Home Assistant's heat mode."""
    entity = _climate(data, "1_badezimmer")
    assert entity.hvac_mode == HVACMode.HEAT
    assert entity.hvac_action == HVACAction.IDLE
    assert entity.native_target_temperature == 22.0
    assert entity.current_humidity == 47


def test_scheduled_room_maps_to_auto(data):
    """A room following its schedule is auto, and a hot valve is heating."""
    entity = _climate(data, "2_wohnzimmer")
    assert entity.hvac_mode == HVACMode.AUTO
    assert entity.hvac_action == HVACAction.HEATING


def test_off_room_maps_to_off(data):
    """An off room reports off for both mode and action."""
    entity = _climate(data, "3_schlafzimmer")
    assert entity.hvac_mode == HVACMode.OFF
    assert entity.hvac_action == HVACAction.OFF


def test_pending_value_wins_until_confirmed(data):
    """A requested setpoint is shown straight away, before the backend agrees."""
    entity = _climate(data, "1_badezimmer")
    entity._pending_temperature = _Pending(25.0, dt_util.utcnow() + PENDING_TIMEOUT)
    assert entity.native_target_temperature == 25.0

    # Once it goes stale the backend's value is trusted again.
    entity._pending_temperature = _Pending(25.0, dt_util.utcnow() - timedelta(seconds=1))
    entity._handle_coordinator_update = lambda: None  # no hass to write state to
    assert entity._pending_temperature.expired


def test_climate_uses_the_native_temperature_members():
    """The members without native_ stop working in Home Assistant 2027.11."""
    deprecated = {"temperature_unit", "current_temperature", "target_temperature"}
    deprecated |= {f"_attr_{name}" for name in deprecated}
    assert deprecated.isdisjoint(vars(KaloSmartClimate))


# -- Retry-After parsing ----------------------------------------------------


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("5", 5.0),
        ("0", 0.0),
        ("5.5", 5.5),
        ("  10  ", 10.0),
        ("-3", 0.0),          # clamped; never wait a negative time
        (None, None),
        ("", None),
        ("later", None),
        ("nan", None),        # float() accepts these, we must not
        ("inf", None),
    ],
)
def test_parse_retry_after_seconds(header, expected):
    """RFC 9110 allows a plain delay in seconds."""
    assert _parse_retry_after(header) == expected


def test_parse_retry_after_http_date_in_future():
    """The other RFC 9110 form is an HTTP date."""
    when = datetime.now(UTC) + timedelta(seconds=120)
    parsed = _parse_retry_after(format_datetime(when, usegmt=True))
    assert parsed is not None
    assert 115 <= parsed <= 121


def test_parse_retry_after_http_date_in_past_is_zero():
    """A date that already passed means we may go straight away."""
    when = datetime.now(UTC) - timedelta(hours=1)
    assert _parse_retry_after(format_datetime(when, usegmt=True)) == 0.0


# -- 429 handling -----------------------------------------------------------


class _FakeResponse:
    """Minimal stand-in for an aiohttp response."""

    def __init__(self, status, headers=None, body=""):
        self.status = status
        self.headers = headers or {}
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise ClientResponseError(None, (), status=self.status)

    async def text(self):
        return self._body


class _FakeSession:
    """Hands out queued responses and records how many requests were made."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0
        self.urls: list[str] = []
        self.tokens: list[str] = []

    async def request(self, method, url, **kwargs):
        self.calls += 1
        self.urls.append(str(url))
        self.tokens.append(kwargs["headers"]["Authorization"])
        return self._responses.pop(0)


def _client(session):
    client = KaloSmartApiClient(session, "a@b.c", "pw")
    client._access_token = "token"
    return client


@pytest.fixture
def no_sleep(monkeypatch):
    """Record sleeps instead of actually waiting."""
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return slept


async def test_429_waits_the_requested_time_then_retries(no_sleep):
    """A short Retry-After is honoured and the call is retried once."""
    session = _FakeSession(
        [
            _FakeResponse(429, {"Retry-After": "2"}),
            _FakeResponse(200, {"Content-Type": "application/json"}, '{"ok": true}'),
        ]
    )
    result = await _client(session)._request("GET", "https://example.test/x")

    assert result == {"ok": True}
    assert session.calls == 2
    assert no_sleep == [2.0]


async def test_429_without_header_uses_the_default_pause(no_sleep):
    """Some backends send no Retry-After; fall back rather than hammering."""
    session = _FakeSession(
        [
            _FakeResponse(429),
            _FakeResponse(200, {"Content-Type": "application/json"}, "[]"),
        ]
    )
    assert await _client(session)._request("GET", "https://example.test/x") == []
    assert no_sleep == [DEFAULT_RETRY_AFTER]


async def test_429_with_a_long_wait_raises_instead_of_blocking(no_sleep):
    """Waiting out a long pause inside one update is worse than failing."""
    session = _FakeSession([_FakeResponse(429, {"Retry-After": "600"})])
    client = _client(session)

    with pytest.raises(KaloSmartRateLimitError) as err:
        await client._request("GET", "https://example.test/x")

    assert err.value.retry_after == 600.0
    assert session.calls == 1
    assert no_sleep == []


async def test_429_retries_only_once(no_sleep):
    """A backend that keeps saying 429 must not loop forever."""
    session = _FakeSession(
        [_FakeResponse(429, {"Retry-After": "1"}), _FakeResponse(429, {"Retry-After": "1"})]
    )
    with pytest.raises(KaloSmartRateLimitError):
        await _client(session)._request("GET", "https://example.test/x")

    assert session.calls == 2
    assert no_sleep == [1.0]


# -- poll interval ----------------------------------------------------------


def test_scan_interval_defaults_to_the_app_cadence():
    """With nothing configured, poll as often as the app itself does."""
    assert resolve_scan_interval({}) == timedelta(seconds=60)


@pytest.mark.parametrize(
    ("stored", "expected_seconds"),
    [
        (120, 120),
        (30, 30),
        (3600, 3600),
        (90.7, 90),        # the number selector hands back a float
        ("90", 90),        # options survive a round trip through .storage
    ],
)
def test_scan_interval_uses_the_configured_value(stored, expected_seconds):
    """A sane configured value is taken as-is."""
    got = resolve_scan_interval({CONF_SCAN_INTERVAL: stored})
    assert got == timedelta(seconds=expected_seconds)


@pytest.mark.parametrize(
    ("stored", "expected_seconds"),
    [
        (0, 30),           # a zero would busy-loop the coordinator
        (5, 30),
        (-60, 30),
        (99999, 3600),
    ],
)
def test_scan_interval_is_clamped(stored, expected_seconds):
    """Values outside the allowed range are clamped, never trusted."""
    assert resolve_scan_interval({CONF_SCAN_INTERVAL: stored}) == timedelta(
        seconds=expected_seconds
    )


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "",
        "abc",
        [60],
        # int() raises OverflowError on these, not ValueError, so they used to
        # escape the guard and stop the integration from loading at all.
        "inf",
        "Infinity",
        "-inf",
        float("inf"),
        "nan",
    ],
)
def test_scan_interval_falls_back_on_junk(stored):
    """Anything unparseable falls back to the default rather than raising."""
    assert resolve_scan_interval({CONF_SCAN_INTERVAL: stored}) == timedelta(seconds=60)


# -- shared Retry-After cooldown ----------------------------------------------


def _ok(body="[]"):
    return _FakeResponse(200, {"Content-Type": "application/json"}, body)


async def test_concurrent_requests_wait_out_a_429_instead_of_sending(no_sleep):
    """Requests issued during a Retry-After pause wait for it, not hit the backend."""
    session = _FakeSession([_FakeResponse(429, {"Retry-After": "2"}), _ok(), _ok(), _ok()])
    client = _client(session)

    await asyncio.gather(*(client._request("GET", "https://example.test/x") for _ in range(3)))

    # One 429 and its retry, then one request each for the other two.
    assert session.calls == 4
    assert len(no_sleep) == 3
    assert all(0 < s <= 2.0 for s in no_sleep)


async def test_long_retry_after_blocks_later_requests_without_sending(no_sleep):
    """Nothing goes out while a long Retry-After is in force."""
    session = _FakeSession([_FakeResponse(429, {"Retry-After": "600"})])
    client = _client(session)

    with pytest.raises(KaloSmartRateLimitError):
        await client._request("GET", "https://example.test/x")
    with pytest.raises(KaloSmartRateLimitError) as err:
        await client._request("PUT", "https://example.test/y", json=1)

    assert session.calls == 1
    assert 590 < err.value.retry_after <= 600
    assert no_sleep == []


async def test_requests_resume_once_the_cooldown_has_passed(no_sleep):
    """An expired pause is forgotten."""
    session = _FakeSession([_ok()])
    client = _client(session)
    client._blocked_until = time.monotonic() - 1

    assert await client._request("GET", "https://example.test/x") == []
    assert client.retry_after_remaining is None
    assert no_sleep == []


async def test_concurrent_401s_renew_the_token_once():
    """Several requests rejected together share one token renewal."""
    session = _FakeSession([_FakeResponse(401)] * 3 + [_ok()] * 3)
    client = _client(session)
    client._refresh_token = "refresh"
    renewals = []

    def fake_refresh():
        time.sleep(0.05)  # runs in an executor; let the other requests pile up
        renewals.append(1)
        return "new-token", "refresh", "id"

    client._refresh_blocking = fake_refresh

    await asyncio.gather(*(client._request("GET", "https://example.test/x") for _ in range(3)))

    assert len(renewals) == 1
    assert session.tokens[:3] == ["Bearer token"] * 3
    assert session.tokens[3:] == ["Bearer new-token"] * 3


async def test_ids_are_escaped_into_one_path_segment():
    """A hostile id cannot steer the request to another path."""
    session = _FakeSession([_ok("")])
    await _client(session).async_set_target_temperature("../v2/devices?x=1", 21.0)

    assert session.urls == [
        "https://api.beyonnex.io/homer/rooms/..%2Fv2%2Fdevices%3Fx%3D1/temperature"
    ]


async def test_redirect_is_an_error_not_a_success():
    """Redirects are not followed, and must not read as an empty success."""
    session = _FakeSession([_FakeResponse(302, {"Location": "https://elsewhere.test/"})])
    with pytest.raises(KaloSmartError):
        await _client(session)._request("GET", "https://example.test/x")


# -- coordinator back-off -----------------------------------------------------


def test_first_error_prefers_auth_then_rate_limit():
    """The failure that needs the user wins over one that just needs patience."""
    rate = KaloSmartRateLimitError("slow down", retry_after=10)
    auth = KaloSmartAuthError("nope")
    other = KaloSmartError("boom")

    assert _first_error(ExceptionGroup("x", [other, rate, auth])) is auth
    assert _first_error(ExceptionGroup("x", [other, rate])) is rate
    assert _first_error(ExceptionGroup("x", [other])) is other
    with pytest.raises(ExceptionGroup):
        _first_error(ExceptionGroup("x", [ValueError()]))


def _fake_coordinator(interval=60):
    return SimpleNamespace(
        config_entry=SimpleNamespace(options={CONF_SCAN_INTERVAL: interval}),
        update_interval=timedelta(seconds=interval),
    )


def test_long_retry_after_stretches_the_poll_interval_then_restores_it():
    """Polling slows to the backend's pause, and recovers after a good poll."""
    coordinator = _fake_coordinator()

    KaloSmartCoordinator._back_off(coordinator, 599.2)
    assert coordinator.update_interval == timedelta(seconds=600)

    KaloSmartCoordinator._restore_interval(coordinator)
    assert coordinator.update_interval == timedelta(seconds=60)


@pytest.mark.parametrize("retry_after", [None, 5.0, 60.0])
def test_short_retry_after_leaves_the_interval_alone(retry_after):
    """A pause no longer than the interval is already covered by it."""
    coordinator = _fake_coordinator()
    KaloSmartCoordinator._back_off(coordinator, retry_after)
    assert coordinator.update_interval == timedelta(seconds=60)


def test_back_off_is_capped_at_the_maximum_interval():
    """A day-long Retry-After still polls hourly; the client refuses locally meanwhile."""
    coordinator = _fake_coordinator()
    KaloSmartCoordinator._back_off(coordinator, 86400)
    assert coordinator.update_interval == timedelta(seconds=3600)


# -- recover-sources path safety ----------------------------------------------


def _load_recover_sources():
    path = Path(__file__).resolve().parents[1] / "docs" / "recover-sources.py"
    spec = importlib.util.spec_from_file_location("recover_sources", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("webpack:///./src/app/app.ts", "src/app/app.ts"),
        ("../../src/main.ts", "src/main.ts"),
        ("....//....//etc/passwd", "..../..../etc/passwd"),  # stays inside out
        ("/etc/passwd", "etc/passwd"),
        ("..\\..\\evil.ts", "evil.ts"),
        ("C:\\Windows\\evil.ts", None),
        ("../..", None),
    ],
)
def test_recover_sources_never_writes_outside_out(tmp_path, source, expected):
    """A crafted source map cannot place files outside the output folder."""
    module = _load_recover_sources()
    dest = module.safe_destination(tmp_path, source)
    if expected is None:
        assert dest is None
    else:
        assert dest == tmp_path.resolve() / expected


# -- failed commands ----------------------------------------------------------


async def test_write_is_repeated_after_a_500(no_sleep):
    """The backend's sporadic 500 on a valid setpoint is worked around."""
    session = _FakeSession([_FakeResponse(500, body="oops"), _ok("")])
    await _client(session).async_set_target_temperature("room", 21.0)

    assert session.calls == 2
    assert no_sleep == [WRITE_RETRY_DELAYS[0]]


async def test_write_gives_up_after_the_last_retry(no_sleep):
    """A backend that stays broken is reported, not retried forever."""
    session = _FakeSession([_FakeResponse(500)] * 3)
    with pytest.raises(KaloSmartServerError):
        await _client(session).async_set_target_temperature("room", 21.0)

    assert session.calls == 3
    assert no_sleep == list(WRITE_RETRY_DELAYS)


async def test_rejected_write_is_not_repeated(no_sleep):
    """A 4xx means the command itself is wrong; sending it again cannot help."""
    session = _FakeSession([_FakeResponse(400)])
    with pytest.raises(KaloSmartError):
        await _client(session).async_set_target_temperature("room", 99.0)

    assert session.calls == 1
    assert no_sleep == []


async def test_reads_are_not_repeated_after_a_500(no_sleep):
    """Polling has its own schedule and needs no extra attempts."""
    session = _FakeSession([_FakeResponse(500)])
    with pytest.raises(KaloSmartServerError):
        await _client(session).async_get_rooms()

    assert session.calls == 1


def _write_coordinator(data, session):
    """Build a coordinator far enough to send commands."""
    coordinator = KaloSmartCoordinator.__new__(KaloSmartCoordinator)
    coordinator.data = data
    coordinator.client = _client(session)
    coordinator._write_lock = asyncio.Lock()
    coordinator.refreshes = 0

    async def refresh():
        coordinator.refreshes += 1

    coordinator.async_request_refresh = refresh
    return coordinator


def _commandable(data, room_id, session):
    """Build a climate entity that can send commands but has no hass."""
    entity = _climate(data, room_id)
    entity.coordinator = _write_coordinator(data, session)
    entity.async_write_ha_state = lambda: None
    return entity


async def test_failed_setpoint_is_not_shown_as_if_it_worked(data, no_sleep):
    """After a failure the entity reports the backend's setpoint again."""
    entity = _commandable(data, "1_badezimmer", _FakeSession([_FakeResponse(500)] * 3))

    with pytest.raises(HomeAssistantError):
        await entity.async_set_temperature(temperature=18.5)

    assert entity.native_target_temperature == 22.0
    assert entity.coordinator.refreshes == 1


async def test_successful_setpoint_stays_pending(data, no_sleep):
    """A command accepted on the second attempt is shown until confirmed."""
    entity = _commandable(
        data, "1_badezimmer", _FakeSession([_FakeResponse(500), _ok("")])
    )
    await entity.async_set_temperature(temperature=18.5)

    assert entity.native_target_temperature == 18.5
    assert entity.coordinator.refreshes == 1


async def test_failed_mode_change_is_reverted(data, no_sleep):
    """The same goes for switching a room off."""
    entity = _commandable(data, "1_badezimmer", _FakeSession([_FakeResponse(500)] * 3))

    with pytest.raises(HomeAssistantError):
        await entity.async_set_hvac_mode(HVACMode.OFF)

    assert entity.hvac_mode == HVACMode.HEAT


async def test_retries_cannot_overtake_a_newer_setpoint(data, monkeypatch):
    """The newest command is sent last, and an older failure leaves it alone."""
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda _seconds: real_sleep(0))

    class Recording(_FakeSession):
        bodies: ClassVar[list[float]] = []

        async def request(self, method, url, **kwargs):
            self.bodies.append(kwargs["json"])
            await real_sleep(0)
            return await super().request(method, url, **kwargs)

    session = Recording([_FakeResponse(500)] * 3 + [_ok("")])
    entity = _commandable(data, "1_badezimmer", session)

    old, new = await asyncio.gather(
        entity.async_set_temperature(temperature=18.0),
        entity.async_set_temperature(temperature=21.0),
        return_exceptions=True,
    )

    assert isinstance(old, HomeAssistantError)
    assert new is None
    assert session.bodies == [18.0, 18.0, 18.0, 21.0]
    assert entity.native_target_temperature == 21.0
