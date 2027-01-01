"""Client for the KALO Smart (Beyonnex "homer") cloud API.

The API is undocumented; see docs/API.md for how it was recovered and what the
payloads look like.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from json import loads as json_loads
from typing import Any
from urllib.parse import quote

from aiohttp import ClientError, ClientResponseError, ClientSession, ClientTimeout

from .const import (
    APP_VERSION,
    BACKEND_BASE_URL,
    COGNITO_CLIENT_ID,
    COGNITO_USER_POOL_ID,
    MODE_OFF,
    MODE_ON,
    RESIDENT_DATA_BASE_URL,
)

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = ClientTimeout(total=30)

# A rejected token looks like either of these, depending on the service.
_AUTH_STATUSES = frozenset({HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN})

# How long to pause when a 429 arrives without a Retry-After header.
DEFAULT_RETRY_AFTER = 5.0
# Beyond this, waiting inside a single update is not worth it: the
# coordinator polls again on its own schedule, and a user-triggered write
# should fail visibly rather than hang.
MAX_RETRY_AFTER_WAIT = 30.0

# Pauses before repeating a write the backend answered with a 5xx. It does that
# now and then for perfectly valid commands that succeed when sent again.
WRITE_RETRY_DELAYS = (2.0, 5.0)


class KaloSmartError(Exception):
    """Base error for this client."""


class KaloSmartAuthError(KaloSmartError):
    """Credentials were rejected."""


class KaloSmartConnectionError(KaloSmartError):
    """The backend could not be reached."""


class KaloSmartServerError(KaloSmartError):
    """The backend failed on its own side (HTTP 5xx)."""


class KaloSmartRateLimitError(KaloSmartError):
    """The backend asked us to slow down."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        """Keep how long the backend asked us to wait, for the caller to log."""
        super().__init__(message)
        self.retry_after = retry_after


def _seg(value: str) -> str:
    """Percent-encode one URL path segment.

    Ids come from the backend; a `/`, `?` or `..` in one must not be able to
    steer the bearer token to a different path.
    """
    return quote(str(value), safe="")


async def _decode(response: Any, method: str, url: str) -> Any:
    """Turn a successful response into the value the caller expects."""
    # Redirects are not followed (nothing here expects one), so a 3xx would
    # otherwise slip through raise_for_status as if it were a success.
    if HTTPStatus.MULTIPLE_CHOICES <= response.status < HTTPStatus.BAD_REQUEST:
        raise KaloSmartError(f"{method} {url} answered with redirect {response.status}")
    try:
        response.raise_for_status()
    except ClientResponseError as err:
        body = await response.text()
        kind = (
            KaloSmartServerError
            if response.status >= HTTPStatus.INTERNAL_SERVER_ERROR
            else KaloSmartError
        )
        raise kind(f"{method} {url} failed with {response.status}: {body[:200]}") from err

    if response.status == HTTPStatus.NO_CONTENT:
        return None

    # Several write endpoints answer 200 with an empty body, and a few reads
    # answer with a bare string rather than JSON, so decode from the text
    # instead of trusting Content-Length.
    body = await response.text()
    if not body:
        return None
    if "application/json" in (response.headers.get("Content-Type") or ""):
        return json_loads(body)
    return body


def _parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header into seconds, or None if it is unusable.

    RFC 9110 allows either a delay in seconds or an HTTP date, and both
    forms turn up in the wild.
    """
    if not value:
        return None
    value = value.strip()

    try:
        seconds = float(value)
    except ValueError:
        pass
    else:
        # Reject nan/inf, which float() otherwise accepts.
        return max(seconds, 0.0) if math.isfinite(seconds) else None

    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        # Older CPython lets an oversized year reach the datetime constructor,
        # which raises OverflowError rather than ValueError.
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    # A date already in the past means "go ahead now".
    return max((when - datetime.now(UTC)).total_seconds(), 0.0)


class KaloSmartApiClient:
    """Talks to the KALO Smart backend on behalf of one account."""

    def __init__(
        self,
        session: ClientSession,
        email: str,
        password: str,
        *,
        hass: Any = None,
    ) -> None:
        """Store credentials; no network traffic happens here."""
        self._session = session
        self._email = email
        self._password = password
        self._hass = hass
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._id_token: str | None = None
        self._auth_lock = asyncio.Lock()
        # Monotonic deadline set by a 429. Shared by every request this client
        # makes, so concurrent calls wait out one pause instead of each
        # retrying on its own, and nothing is sent while it is in force.
        self._blocked_until: float | None = None

    @property
    def retry_after_remaining(self) -> float | None:
        """Seconds left on the backend's last Retry-After, or None if clear."""
        if self._blocked_until is None:
            return None
        remaining = self._blocked_until - time.monotonic()
        if remaining <= 0:
            self._blocked_until = None
            return None
        return remaining

    def _extend_cooldown(self, seconds: float) -> None:
        """Push the shared deadline out to at least `seconds` from now."""
        deadline = time.monotonic() + seconds
        if self._blocked_until is None or deadline > self._blocked_until:
            self._blocked_until = deadline

    # -- authentication -----------------------------------------------------

    async def _run_blocking(self, func: Any, *args: Any) -> Any:
        """Run pycognito's blocking boto3 calls off the event loop."""
        if self._hass is not None:
            return await self._hass.async_add_executor_job(func, *args)
        return await asyncio.get_running_loop().run_in_executor(None, func, *args)

    def _authenticate_blocking(self) -> tuple[str, str, str]:
        """Perform the Cognito SRP login. Runs in an executor."""
        # Imported lazily so that merely loading the module does not pull in
        # boto3, and so a missing dependency surfaces as a setup error.
        from botocore.exceptions import ClientError as BotoClientError  # noqa: PLC0415
        from pycognito import Cognito  # noqa: PLC0415
        from pycognito.exceptions import (  # noqa: PLC0415
            ForceChangePasswordException,
            MFAChallengeException,
        )

        user = Cognito(
            COGNITO_USER_POOL_ID,
            COGNITO_CLIENT_ID,
            username=self._email,
        )
        try:
            user.authenticate(password=self._password)
        except MFAChallengeException as err:
            raise KaloSmartAuthError(
                "Account requires multi-factor authentication, which this "
                "integration cannot complete"
            ) from err
        except ForceChangePasswordException as err:
            raise KaloSmartAuthError(
                "Cognito requires this account to set a new password; do that "
                "in the KALO Smart app first"
            ) from err
        except BotoClientError as err:
            code = err.response.get("Error", {}).get("Code", "")
            if code in (
                "NotAuthorizedException",
                "UserNotFoundException",
                "UserNotConfirmedException",
            ):
                raise KaloSmartAuthError(f"Login rejected by Cognito: {code}") from err
            raise KaloSmartConnectionError(f"Cognito error: {code or err}") from err
        except (OSError, ClientError) as err:
            raise KaloSmartConnectionError(f"Cannot reach Cognito: {err}") from err

        return user.access_token, user.refresh_token, user.id_token

    def _refresh_blocking(self) -> tuple[str, str, str]:
        """Exchange the refresh token for a fresh access token."""
        from botocore.exceptions import ClientError as BotoClientError  # noqa: PLC0415
        from pycognito import Cognito  # noqa: PLC0415

        user = Cognito(
            COGNITO_USER_POOL_ID,
            COGNITO_CLIENT_ID,
            username=self._email,
            id_token=self._id_token,
            refresh_token=self._refresh_token,
            access_token=self._access_token,
        )
        try:
            user.renew_access_token()
        except BotoClientError as err:
            code = err.response.get("Error", {}).get("Code", "")
            # A revoked or expired refresh token means a full re-login.
            raise KaloSmartAuthError(f"Token refresh rejected: {code or err}") from err
        except (OSError, ClientError) as err:
            raise KaloSmartConnectionError(f"Cannot reach Cognito: {err}") from err

        return user.access_token, user.refresh_token or self._refresh_token, user.id_token

    async def _login_locked(self) -> None:
        """Perform a full login. The caller holds the auth lock."""
        (
            self._access_token,
            self._refresh_token,
            self._id_token,
        ) = await self._run_blocking(self._authenticate_blocking)
        _LOGGER.debug("Authenticated with Cognito as %s", self._email)

    async def async_login(self) -> None:
        """Authenticate, replacing any existing session."""
        async with self._auth_lock:
            await self._login_locked()

    async def _async_ensure_login(self) -> None:
        """Log in unless a concurrent request already did."""
        async with self._auth_lock:
            if self._access_token is None:
                await self._login_locked()

    async def _async_reauthenticate(self, stale_token: str | None) -> None:
        """Refresh the access token, falling back to a full login.

        `stale_token` is the token the rejected request carried. When several
        requests are rejected together, only the first renews; the rest find
        the token already replaced and reuse it.
        """
        async with self._auth_lock:
            if self._access_token is not None and self._access_token != stale_token:
                return
            if self._refresh_token:
                try:
                    (
                        self._access_token,
                        self._refresh_token,
                        self._id_token,
                    ) = await self._run_blocking(self._refresh_blocking)
                    return
                except KaloSmartAuthError:
                    _LOGGER.debug("Refresh token no longer valid, logging in again")

            await self._login_locked()

    # -- transport ----------------------------------------------------------

    async def _request(
        self,
        method: str,
        url: str,
        *,
        json: Any = None,
        _auth_retry: bool = True,
        _rate_limit_retry: bool = True,
    ) -> Any:
        """Send one authenticated request.

        Renews the token once on a 401/403, and waits out a 429 once when the
        backend asks for a short enough pause. While a Retry-After from any
        earlier request is still running, nothing is sent: the call waits it
        out if it is short, and fails at once otherwise.
        """
        if _rate_limit_retry:
            remaining = self.retry_after_remaining
            if remaining is not None:
                if remaining > MAX_RETRY_AFTER_WAIT:
                    raise KaloSmartRateLimitError(
                        f"{method} {url} not sent; backend asked to retry after "
                        f"{remaining:.0f}s",
                        retry_after=remaining,
                    )
                _LOGGER.debug("Waiting %.1fs for Retry-After before %s", remaining, url)
                await asyncio.sleep(remaining)
                # That was this call's one wait; another 429 is final.
                _rate_limit_retry = False

        if self._access_token is None:
            await self._async_ensure_login()

        token = self._access_token
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "App-Version": APP_VERSION,
        }

        try:
            response = await self._session.request(
                method,
                url,
                headers=headers,
                json=json,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            )
        except TimeoutError as err:
            raise KaloSmartConnectionError(f"Timeout calling {url}") from err
        except ClientError as err:
            raise KaloSmartConnectionError(f"Error calling {url}: {err}") from err

        # Only read on the 429 path, where the branch below always sets it.
        wait_for: float = DEFAULT_RETRY_AFTER

        async with response:
            if response.status in _AUTH_STATUSES:
                if not _auth_retry:
                    raise KaloSmartAuthError(f"Not authorised for {url}")
                # Renewed below, once the connection is released.

            elif response.status == HTTPStatus.TOO_MANY_REQUESTS:
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                wait_for = DEFAULT_RETRY_AFTER if retry_after is None else retry_after
                self._extend_cooldown(wait_for)
                if not _rate_limit_retry or wait_for > MAX_RETRY_AFTER_WAIT:
                    raise KaloSmartRateLimitError(
                        f"{method} {url} was rate limited"
                        + (
                            f"; backend asked to retry after {retry_after:.0f}s"
                            if retry_after is not None
                            else " without a Retry-After header"
                        ),
                        retry_after=retry_after,
                    )

            else:
                return await _decode(response, method, url)

        # Both retries happen out here, so the connection is back in the pool
        # rather than held open across a renewal or a Retry-After pause.
        if response.status in _AUTH_STATUSES:
            _LOGGER.debug("Got %s from %s, renewing token", response.status, url)
            await self._async_reauthenticate(token)
            return await self._request(
                method,
                url,
                json=json,
                _auth_retry=False,
                _rate_limit_retry=_rate_limit_retry,
            )

        # A concurrent 429 may have pushed the shared deadline further out.
        wait_for = max(wait_for, self.retry_after_remaining or 0.0)
        _LOGGER.debug("Rate limited by %s, waiting %.1fs before one retry", url, wait_for)
        await asyncio.sleep(wait_for)
        return await self._request(
            method,
            url,
            json=json,
            _auth_retry=_auth_retry,
            _rate_limit_retry=False,
        )

    async def _write(self, method: str, url: str, *, json: Any) -> None:
        """Send a command, repeating it when the backend answers with a 5xx.

        Safe because every write sets an absolute value, so a command that did
        get through before the error is merely sent twice.
        """
        for delay in WRITE_RETRY_DELAYS:
            try:
                await self._request(method, url, json=json)
            except KaloSmartServerError as err:
                _LOGGER.debug("%s; repeating in %.0fs", err, delay)
                await asyncio.sleep(delay)
            else:
                return
        await self._request(method, url, json=json)

    # -- reads --------------------------------------------------------------

    async def async_get_room_groups(self) -> list[dict[str, Any]]:
        """Return the homes this account can see."""
        result = await self._request("GET", f"{RESIDENT_DATA_BASE_URL}api/v1/room-groups")
        return result or []

    async def async_get_rooms(self) -> list[dict[str, Any]]:
        """Return every room with its current state."""
        result = await self._request("GET", f"{BACKEND_BASE_URL}v2/rooms")
        return result or []

    async def async_get_devices(self) -> list[dict[str, Any]]:
        """Return every device with its telemetry."""
        result = await self._request("GET", f"{BACKEND_BASE_URL}v2/devices")
        return result or []

    async def async_get_room_names(self, room_group_id: str) -> dict[str, str]:
        """Return the user's custom room names as {room_id: name}."""
        result = await self._request(
            "GET",
            f"{RESIDENT_DATA_BASE_URL}api/v1/room-groups/{_seg(room_group_id)}/room-names",
        )
        return result or {}

    # -- writes -------------------------------------------------------------

    async def async_set_target_temperature(self, room_id: str, temperature: float) -> None:
        """Set a room's setpoint. The body is a bare JSON number."""
        await self._write(
            "PUT", f"{BACKEND_BASE_URL}rooms/{_seg(room_id)}/temperature", json=temperature
        )

    async def async_set_room_off(self, room_id: str, off: bool) -> None:
        """Turn a room off, or hand control back to manual/schedule."""
        await self._write(
            "PUT",
            f"{BACKEND_BASE_URL}v2/rooms/{_seg(room_id)}/operational-mode",
            json={"mode": MODE_OFF if off else MODE_ON},
        )

    async def async_set_schedule_active(self, room_id: str, active: bool) -> None:
        """Enable or disable a room's schedule (auto mode)."""
        await self._write(
            "POST", f"{BACKEND_BASE_URL}schedulers/{_seg(room_id)}/state", json=active
        )

    async def async_set_open_window_detection(self, room_id: str, enabled: bool) -> None:
        """Toggle open-window detection for a room."""
        await self._write(
            "PUT", f"{BACKEND_BASE_URL}rooms/{_seg(room_id)}/openWindowDetection", json=enabled
        )

    async def async_set_child_lock(self, eui: str, enabled: bool) -> None:
        """Toggle the child lock on one thermostat, addressed by bare EUI."""
        await self._write(
            "PUT", f"{BACKEND_BASE_URL}devices/{_seg(eui)}/childLock", json=enabled
        )

    async def async_set_room_group_profile(self, room_group_id: str, profile: str) -> None:
        """Switch a home between the away and schedule profiles."""
        await self._write(
            "PUT",
            f"{RESIDENT_DATA_BASE_URL}api/v1/room-groups/{_seg(room_group_id)}/profile",
            json={"name": profile},
        )


# thingIds look like `io.beyonnex.connect:eui70b3d52dd3002171`; the childLock
# endpoint is addressed by the bare EUI-64 that follows the `:eui` marker.
_EUI_RE = re.compile(r":eui([0-9a-fA-F]+)\Z")


def device_eui(thing_id: str | None) -> str | None:
    """Extract the bare EUI the childLock endpoint expects from a thingId.

    `io.beyonnex.connect:eui70b3d52dd3002171` -> `70b3d52dd3002171`
    """
    if not thing_id:
        return None
    match = _EUI_RE.search(thing_id)
    return match.group(1) if match else None
