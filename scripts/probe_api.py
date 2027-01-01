#!/usr/bin/env python3
"""Probe the KALO Smart API against a real account.

Read-only by default: it logs in and dumps what the backend reports, which is
how you confirm the reverse-engineered payloads in docs/API.md match your own
installation before trusting the Home Assistant integration.

    pip install pycognito aiohttp
    python3 scripts/probe_api.py --email you@example.com

Add --write-temp ROOM_ID=21.5 to also exercise one write. Writes travel over
LoRaWAN and take minutes to show up, so the script will not see the change.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import sys

import aiohttp

BACKEND = "https://api.beyonnex.io/homer/"
RESIDENT = "https://api.beyonnex.io/resident-data/"
USER_POOL_ID = "eu-central-1_OQPAAY4lb"
CLIENT_ID = "7r3k7jf5a5eg23cu275ha3vbi5"
APP_VERSION = "1.7.3"

# Fields worth redacting from a dump someone might paste into an issue.
SENSITIVE_KEYS = {
    "displayName",
    "email",
    "id",
    "roomGroupId",
    "roomId",
    "roomIds",
    "serial",
    "thingId",
    "userDeviceName",
}


class Redactor:
    """Replace identifiers with stable placeholders, so a dump stays readable.

    The same id always maps to the same placeholder, which keeps the links
    between rooms, devices and homes visible without revealing them.
    """

    def __init__(self, enabled: bool) -> None:
        """Pass-through unless `enabled`."""
        self.enabled = enabled
        self._seen: dict[str, str] = {}

    def token(self, value: object) -> object:
        """Return the placeholder for one identifier."""
        if not self.enabled or value in (None, ""):
            return value
        if isinstance(value, list):
            return [self.token(v) for v in value]
        key = str(value)
        if key not in self._seen:
            self._seen[key] = f"<id-{len(self._seen) + 1}>"
        return self._seen[key]

    def __call__(self, obj: object) -> object:
        """Redact a decoded JSON payload."""
        if not self.enabled:
            return obj
        if isinstance(obj, dict):
            return {
                k: self.token(v) if k in SENSITIVE_KEYS else self(v) for k, v in obj.items()
            }
        if isinstance(obj, list):
            return [self(v) for v in obj]
        return obj

    def names(self, names: dict[str, object]) -> object:
        """Redact {home_id: {room_id: custom name}}, where ids are the keys."""
        if not self.enabled:
            return names
        return {
            self.token(home): (
                {self.token(room): "<redacted>" for room in rooms}
                if isinstance(rooms, dict)
                else rooms
            )
            for home, rooms in names.items()
        }


def login(email: str, password: str) -> str:
    """Return a Cognito access token."""
    from pycognito import Cognito

    user = Cognito(USER_POOL_ID, CLIENT_ID, username=email)
    user.authenticate(password=password)
    return user.access_token


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", required=True)
    parser.add_argument(
        "--password",
        help="prompted for when omitted; passing it here leaves it in your shell "
        "history and visible to other users in the process list",
    )
    parser.add_argument(
        "--redact", action="store_true", help="blank identifiers in the output"
    )
    parser.add_argument(
        "--write-temp",
        metavar="ROOM_ID=TEMP",
        help="set one room's target temperature, to test a write",
    )
    args = parser.parse_args()
    redact = Redactor(args.redact)

    password = args.password or getpass.getpass("KALO Smart password: ")

    loop = asyncio.get_running_loop()
    try:
        token = await loop.run_in_executor(None, login, args.email, password)
    except Exception as err:
        print(f"Login failed: {type(err).__name__}: {err}", file=sys.stderr)
        return 1
    print("Login OK\n")

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "App-Version": APP_VERSION,
    }

    async with aiohttp.ClientSession(headers=headers) as session:

        async def get(url: str) -> object:
            async with session.get(url) as response:
                print(f"GET {url} -> {response.status}")
                if response.status >= 400:
                    print(f"  {(await response.text())[:300]}")
                    return None
                return await response.json()

        homes = await get(f"{RESIDENT}api/v1/room-groups")
        rooms = await get(f"{BACKEND}v2/rooms")
        devices = await get(f"{BACKEND}v2/devices")

        names: dict[str, object] = {}
        for home in homes or []:
            if home.get("id"):
                names[home["id"]] = await get(
                    f"{RESIDENT}api/v1/room-groups/{home['id']}/room-names"
                )

        print("\n=== room-groups ===")
        print(json.dumps(redact(homes), indent=2, ensure_ascii=False))
        print("\n=== room-names ===")
        print(json.dumps(redact.names(names), indent=2, ensure_ascii=False))
        print("\n=== rooms ===")
        print(json.dumps(redact(rooms), indent=2, ensure_ascii=False))
        print("\n=== devices ===")
        print(json.dumps(redact(devices), indent=2, ensure_ascii=False))

        print("\n=== summary ===")
        for room in rooms or []:
            room_devices = [d for d in devices or [] if d.get("roomId") == room.get("id")]
            print(
                f"  {redact.token(room.get('id'))!s:30} {room.get('usageType', ''):16} "
                f"now={room.get('averageTemperature')}°C "
                f"target={room.get('maximumTargetTemperature')}°C "
                f"valve={room.get('radiatorStatus')} "
                f"off={room.get('isTurnedOff')} schedule={room.get('isScheduleActive')} "
                f"devices={len(room_devices)}"
            )

        if args.write_temp:
            room_id, _, value = args.write_temp.partition("=")
            url = f"{BACKEND}rooms/{room_id}/temperature"
            async with session.put(url, json=float(value)) as response:
                body = await response.text()
                print(f"\nPUT {url} json={float(value)} -> {response.status} {body[:200]}")
            print(
                "The backend queues this for the next LoRaWAN downlink; check the "
                "app in a few minutes."
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
