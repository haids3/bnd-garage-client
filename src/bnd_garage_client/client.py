"""Runtime control over the hub's session-based control API (port 8989).

Everything here runs after pairing (see pairing.py) has produced Credentials
- this never talks to the vendor's cloud service, only the hub itself on the
LAN.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import TracebackType
from typing import Any, Self

import aiohttp

from .const import (
    ADVANCED_PARAMETER_FIELDS,
    CMD_AUXILIARY_RELAY,
    CMD_CLOSE,
    CMD_LIGHT_TOGGLE,
    CMD_OPEN,
    CMD_PHONE_LOCKOUT,
    CMD_REMOTE_CONTROL_LOCKOUT,
    CMD_STOP,
    COMMAND_GRACE_SECONDS,
    CONTROL_HEADERS,
    CONTROL_PORT,
    MAX_RATE_LIMIT_WAIT_SECONDS,
    PERCENT_OPEN_CMD_BASE,
    PERCENT_OPEN_MAX,
    PERCENT_OPEN_MIN,
    PERCENT_OPEN_STEP,
    SESSION_LIFETIME_SECONDS,
)
from .crypto import encrypt_control, sign_hmac
from .errors import AuthenticationError, HubCommandError, HubUnreachableError
from .models import (
    ActivityLogEntry,
    Credentials,
    HubInfo,
    HubStatus,
    PresetAction,
    ToggleState,
    WifiSample,
    status_from_raw,
)
from .transport import hub_ssl_context


def _effective_command(action: dict[str, Any]) -> int | None:
    """Resolve an aux-list entry's command, whatever field it's encoded in.

    Codes >= 256 (e.g. the phone-lockout toggle) appear here as
    `{"base": command - 256}` instead of `{"cmd": command}` - see
    `_action_for_command`. Reversing that split lets every toggle slot be
    matched against its `CMD_*` pair uniformly.
    """
    if "cmd" in action:
        return action["cmd"]
    if "base" in action:
        return action["base"] + 256
    return None


_ToggleFields = tuple[
    ToggleState | None, ToggleState | None, ToggleState | None, ToggleState | None
]


def _split_features(
    actions: list[dict[str, Any]],
) -> tuple[tuple[PresetAction, ...], _ToggleFields]:
    """Split the hub's feature list into position presets and its toggle slots
    (light, auxiliary relay, remote-control lockout, phone lockout).

    All four are the same underlying mechanism: whichever command the hub
    currently lists for a slot is the one that flips it to the opposite
    state. The auxiliary relay showing no observable effect on earlier hubs
    tested turned out to be a hub-side configuration issue (its output
    duration set to 0 seconds), not the relay being genuinely unwired.
    Both lockouts turned out to live here too, not in a separate `device`
    field as first assumed - each appears as an aux-list entry titled
    "Lockout", one encoded via "cmd" (remote-control) and one via "base"
    (phone) - unrecognized, they'd otherwise leak through as meaningless
    one-shot preset buttons.
    """
    presets: list[PresetAction] = []
    light: ToggleState | None = None
    auxiliary: ToggleState | None = None
    remote_control_lockout: ToggleState | None = None
    phone_lockout: ToggleState | None = None
    for action in actions:
        command = _effective_command(action.get("action", {}))
        if command is None:
            continue
        if command in CMD_LIGHT_TOGGLE:
            light = ToggleState(command=command, is_on=command == CMD_LIGHT_TOGGLE[1])
        elif command in CMD_AUXILIARY_RELAY:
            auxiliary = ToggleState(
                command=command, is_on=command == CMD_AUXILIARY_RELAY[1]
            )
        elif command in CMD_REMOTE_CONTROL_LOCKOUT:
            remote_control_lockout = ToggleState(
                command=command, is_on=command == CMD_REMOTE_CONTROL_LOCKOUT[1]
            )
        elif command in CMD_PHONE_LOCKOUT:
            phone_lockout = ToggleState(
                command=command, is_on=command == CMD_PHONE_LOCKOUT[1]
            )
        else:
            presets.append(PresetAction(command=command, label=action.get("title", "")))
    return tuple(presets), (light, auxiliary, remote_control_lockout, phone_lockout)


def _parse_activity(log: dict[str, Any]) -> ActivityLogEntry | None:
    """Parse the hub's own last-action log entry, if it reported one."""
    if not log:
        return None
    return ActivityLogEntry(
        text=log.get("text", ""),
        log_id=log.get("logId", 0),
        logged_at=log.get("time", 0),
        alert=log.get("alert", 0),
    )


_LOG_TYPES_HIDDEN_BY_VENDOR_APP = frozenset((0, 21))
"""logType values the vendor app itself filters out of the log view - unclear
what they represent, just noise it doesn't show either."""


def _parse_device_logs(logs: list[dict[str, Any]]) -> list[ActivityLogEntry]:
    """Parse `app/res/log`'s full log history into the same shape as
    `_parse_activity`'s single entry - same fields, just many of them.
    """
    return [
        ActivityLogEntry(
            text=entry.get("text", ""),
            log_id=entry.get("logId", 0),
            logged_at=entry.get("time", 0),
            alert=entry.get("alert", 0),
        )
        for entry in logs
        if entry.get("logType") not in _LOG_TYPES_HIDDEN_BY_VENDOR_APP
    ]


def _hub_info_from_raw(data: dict[str, Any]) -> HubInfo:
    """Parse `app/res/base/info`'s human-readable-key response shape."""
    ap_name = data.get("AP Name", "")
    return HubInfo(
        name=data.get("Hub Name", ""),
        ap_name=ap_name,
        serial_number=ap_name[3:],
        version=data.get("Hub Version", ""),
        firmware=data.get("Hub Firmware", ""),
        timezone=data.get("Timezone", ""),
        saved_network=data.get("Saved Network", ""),
        ip_address=data.get("IP Address", ""),
        mac_address=data.get("MAC Address", ""),
        wifi_signal=data.get("Wi-Fi Signal", ""),
    )


def _action_for_command(command: int) -> dict[str, int]:
    """Build the `action` field for `send_command` - see its docstring for why
    codes >= 256 need a different shape than everything else.
    """
    if command >= 256:
        return {"base": command - 256}
    return {"cmd": command}


def _percent_open_command(percent: int) -> int:
    """Convert a percent-open target into its `send_command` code.

    Live-tested against a real hub: 50 -> cmd 41 -> door settled at
    position 49 (mechanical tolerance, not a formula error).
    """
    if percent % PERCENT_OPEN_STEP != 0 or not (
        PERCENT_OPEN_MIN <= percent <= PERCENT_OPEN_MAX
    ):
        raise ValueError(
            f"percent must be a multiple of {PERCENT_OPEN_STEP} between "
            f"{PERCENT_OPEN_MIN} and {PERCENT_OPEN_MAX}, got {percent}"
        )
    return PERCENT_OPEN_CMD_BASE + percent // PERCENT_OPEN_STEP


def _device_id_of(entry: dict[str, Any]) -> str | None:
    """Return the device ID of one `app/res/devices/fetch` entry, if it has one."""
    device = entry.get("device", {})
    device_id = entry.get("deviceId") or device.get("deviceId") or device.get("id")
    return str(device_id) if device_id else None


def _select_device(
    devices: list[dict[str, Any]], device_id: str, only_door: bool
) -> dict[str, Any] | None:
    """Pick the entry for `device_id` out of a `devices/fetch` reply.

    An entry that says it is another door is never used: with one of two doors
    removed, the hub may list just the other. The exception is a lone entry when
    we only know the one door (`only_door`). There is nothing to mix it up with,
    and an ID written differently mustn't cost the user their only door.
    """
    ids = [_device_id_of(entry) for entry in devices]
    if device_id in ids:
        return devices[ids.index(device_id)]
    if devices and not any(ids):
        return devices[0]
    if len(devices) == 1 and only_door:
        return devices[0]
    return None


def _message_body(message: dict[str, Any]) -> dict[str, Any]:
    """Decode a reply message's `data` field, itself a JSON object in a string."""
    try:
        body = json.loads(message.get("data") or "{}")
    except (TypeError, ValueError) as err:
        raise HubUnreachableError(
            "hub sent a reply that could not be understood"
        ) from err
    return body if isinstance(body, dict) else {}


def _parse_wifi_diagnostics(samples: list[dict[str, Any]]) -> list[WifiSample]:
    """Parse `app/res/network/diagnostics`'s `{x, y}` sample array.

    The vendor SDK's own decompiled parser for this endpoint looked like it
    had a bug (each sample built but never appended to the returned list) -
    live-tested against a real hub and it isn't one here: real samples come
    back fine. Left as a note in case it turns out to be hub/firmware-
    version-dependent after all.
    """
    return [
        WifiSample(at=sample.get("x", 0), signal_dbm=sample.get("y", 0))
        for sample in samples
    ]


class HubClient:
    """Async client for a paired hub's runtime control API."""

    def __init__(
        self,
        host: str,
        credentials: Credentials,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        """Initialize the client for `host`, authenticating with `credentials`.

        Owns and creates its own `aiohttp.ClientSession` (with the TLS
        settings the hub requires) unless one is passed in, in which case the
        caller is responsible for closing it.
        """
        self._host = host
        self._credentials = credentials
        self._owns_http_session = session is None
        self._http = session or aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(ssl=hub_ssl_context())
        )
        self._session_token = ""
        self._session_secret = ""
        self._session_established_at = 0.0
        self._wait_until = 0.0
        self._session_lock = asyncio.Lock()
        """A hub with multiple devices shares one HubClient/session across
        several concurrently-polling coordinators - this serializes access to
        the mutable session-negotiation state above, which isn't safe for
        concurrent use otherwise."""
        self._commands = 0
        self._no_command = asyncio.Event()
        self._no_command.set()
        """Cleared while a command is waiting or being sent: reads give way."""
        self._read_scope: asyncio.Timeout | None = None
        """The timeout around the read being sent, for a command to cut short."""

    @property
    def devices(self) -> tuple[str, ...]:
        """Every device ID this client's credentials have access to."""
        return self._credentials.devices

    @property
    def _base_url(self) -> str:
        return f"https://{self._host}:{CONTROL_PORT}"

    async def close(self) -> None:
        """Close the underlying HTTP session, if this client owns it."""
        if self._owns_http_session:
            await self._http.close()

    async def __aenter__(self) -> Self:
        """Enter the async context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Exit the async context manager, closing an owned HTTP session."""
        await self.close()

    async def connect(self) -> None:
        """Establish a control-API session, validating the stored credentials."""
        await self._establish_session()

    async def get_status(self, device_id: str) -> HubStatus:
        """Fetch one device's current status: door position/rate plus any features.

        Raises HubUnreachableError if the reply holds no status for the device.
        An empty snapshot would be indistinguishable from a door that really
        reports no position, light or presets.
        """
        request = json.dumps({"deviceId": device_id}, separators=(",", ":"))
        for message in await self._read("app/res/devices/fetch", request):
            if message.get("processState") != 0:
                continue
            entry = _select_device(
                _message_body(message).get("devices", []),
                device_id,
                len(self.devices) == 1,
            )
            if entry is None:
                continue
            device = entry.get("device", {})
            position = device.get("position")
            presets, toggles = _split_features(entry.get("aux", []))
            light, auxiliary, remote_control_lockout, phone_lockout = toggles
            activity = _parse_activity(entry.get("log", {}))
            return status_from_raw(
                position=position if position is not None else -1,
                rate=device.get("rate") or 0,
                name=entry.get("name", ""),
                presets=presets,
                light=light,
                auxiliary=auxiliary,
                activity=activity,
                remote_control_lockout=remote_control_lockout,
                phone_lockout=phone_lockout,
            )
        raise HubUnreachableError("hub returned no status for this device")

    async def get_device_ids(self) -> tuple[str, ...]:
        """Fetch every device ID this phone currently has access to on the hub.

        Unlike `get_status`, which fetches one device by its ID, this uses
        the same endpoint with an empty request body to enumerate all of
        them - used to detect a device added to the hub after pairing.
        """
        request = json.dumps({}, separators=(",", ":"))
        for message in await self._read("app/res/devices/fetch", request):
            if message.get("processState") != 0:
                continue
            entries = _message_body(message).get("devices", [])
            return tuple(
                device_id
                for entry in entries
                if (device_id := _device_id_of(entry)) is not None
            )
        return ()

    async def get_hub_info(self) -> HubInfo | None:
        """Fetch the hub's own identity/network info (name, firmware, WiFi, ...)."""
        request = json.dumps({}, separators=(",", ":"))
        for message in await self._read("app/res/base/info", request):
            if message.get("processState") != 0:
                continue
            return _hub_info_from_raw(_message_body(message))
        return None

    async def get_device_logs(self, device_id: str) -> list[ActivityLogEntry]:
        """Fetch one device's full log history (auto-close, faults, etc.)."""
        request = json.dumps({"deviceId": device_id}, separators=(",", ":"))
        for message in await self._read("app/res/log", request):
            if message.get("processState") != 0:
                continue
            return _parse_device_logs(_message_body(message).get("logs", []))
        return []

    async def get_wifi_diagnostics(self) -> list[WifiSample]:
        """Fetch the hub's recent WiFi signal-strength history."""
        request = json.dumps({}, separators=(",", ":"))
        for message in await self._read("app/res/network/diagnostics", request):
            if message.get("processState") != 0:
                continue
            raw = json.loads(message.get("data", "[]"))
            return _parse_wifi_diagnostics(raw if isinstance(raw, list) else [])
        return []

    async def set_advanced_parameter(
        self, device_id: str, code: int, value: int
    ) -> None:
        """Set one of a device's advanced parameters.

        `code` is one of the `PARAM_*` constants in const.py (e.g.
        `PARAM_AUTO_CLOSE_SEC`). The control API expects a differently-named
        JSON field per parameter rather than a generic `{code, value}` pair -
        that shape is only used by the SDK protocol's equivalent RPC.
        """
        field = ADVANCED_PARAMETER_FIELDS.get(code)
        if field is None:
            raise ValueError(f"unknown advanced parameter code: {code}")
        request = json.dumps(
            {"deviceId": device_id, field: value},
            separators=(",", ":"),
        )
        for message in await self._command("app/res/devices/edit", request):
            if message.get("processState") == -1:
                _raise_for_error(message)

    async def open_door(self, device_id: str) -> None:
        """Open the garage door."""
        await self.send_command(device_id, CMD_OPEN)

    async def close_door(self, device_id: str) -> None:
        """Close the garage door."""
        await self.send_command(device_id, CMD_CLOSE)

    async def stop_door(self, device_id: str) -> None:
        """Stop the garage door mid-travel."""
        await self.send_command(device_id, CMD_STOP)

    async def set_open_percent(self, device_id: str, percent: int) -> None:
        """Move the door to an exact percent-open position.

        `percent` must be a multiple of 5 between 5 and 95 inclusive - the
        hub doesn't support arbitrary values, only this fixed step size.
        Raises ValueError for anything else; requires the door's
        `openPercentageSupported` capability, which this method doesn't
        check itself (not currently surfaced on `HubStatus`).
        """
        await self.send_command(device_id, _percent_open_command(percent))

    async def set_remote_control_lockout(self, device_id: str, enabled: bool) -> None:
        """Enable/disable physical remotes and wall buttons.

        Live-tested: has no effect on app-protocol control either way.
        """
        await self.send_command(
            device_id, CMD_REMOTE_CONTROL_LOCKOUT[0 if enabled else 1]
        )

    async def set_phone_lockout(self, device_id: str, enabled: bool) -> None:
        """Enable/disable app-protocol control (open/close/stop/etc).

        Status reads keep working regardless. Live-tested: turning this
        back off is never itself blocked by the lockout.
        """
        await self.send_command(device_id, CMD_PHONE_LOCKOUT[0 if enabled else 1])

    async def send_command(self, device_id: str, command: int) -> None:
        """Send a raw command code - used for the light toggle and any preset.

        `command` values for presets/light come from a prior `get_status()`
        call's `HubStatus.presets`/`.light`, not from anything fixed here.

        Codes >= 256 (e.g. the phone-lockout toggle) don't fit in the
        `action.cmd` field the hub expects for everything else - the vendor
        SDK splits them into `action.base = command - 256` instead.

        Never sent twice: only a call the hub rejected outright (HTTP 403,
        before acting on it) is repeated. An error after the hub has accepted
        the command is not raised, since the door is already moving by then.
        """
        action = _action_for_command(command)
        request = json.dumps(
            {"deviceId": device_id, "action": action},
            separators=(",", ":"),
        )
        messages = await self._command("app/res/action", request)
        for message in messages:
            state = message.get("processState", -1)
            if state == 1:
                # Accepted but still processing - the result lands in a
                # follow-up poll rather than this response.
                await asyncio.sleep(1.5)
                try:
                    results = await self._read("app/res/messages", "")
                except (AuthenticationError, HubUnreachableError):
                    # Only the outcome is unknown. Raising would report a
                    # command that is being carried out as one that failed.
                    return
                for polled in results:
                    if polled.get("processState") == -1:
                        _raise_for_error(polled)
                return
            if state == -1:
                _raise_for_error(message)
            # state == 0: completed synchronously, nothing further to do.

    async def _establish_session(self) -> None:
        try:
            async with self._http.post(
                f"{self._base_url}/app/connect",
                json={
                    "bsid": self._credentials.hub_id,
                    "phoneId": self._credentials.phone_id,
                    "phonePassword": self._credentials.phone_password,
                    "userPassword": self._credentials.user_password,
                    "communicationType": 1,
                },
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status in (401, 403):
                    raise AuthenticationError("hub rejected the stored credentials")
                if response.status != 200:
                    body = await response.text()
                    raise HubUnreachableError(
                        f"connect failed: HTTP {response.status} {body[:150]}"
                    )
                reply = await response.json(content_type=None)
                session_token = reply["sessionId"]
                session_secret = reply["sessionSecret"]
        except TimeoutError as err:
            raise HubUnreachableError(
                f"timed out connecting to hub at {self._host}"
            ) from err
        except aiohttp.ClientError as err:
            raise HubUnreachableError(
                f"could not reach hub at {self._host}: {err}"
            ) from err
        except (KeyError, TypeError, ValueError) as err:
            raise HubUnreachableError(
                "hub sent a connect reply that could not be understood"
            ) from err

        self._session_token = session_token
        self._session_secret = session_secret
        self._session_established_at = time.monotonic()
        self._note_rate_limit(reply.get("data", {}))

    def _note_rate_limit(self, data_field: Any) -> None:
        """Remember how long the hub wants us to wait before the next call."""
        if isinstance(data_field, str):
            try:
                data_field = json.loads(data_field)
            except ValueError:
                data_field = {}
        user_access = (
            data_field.get("userAccess") if isinstance(data_field, dict) else None
        )
        retry_after_ms = (user_access or {}).get("nextAccess") or 0
        remaining = retry_after_ms - int(time.time() * 1000)
        self._wait_until = time.monotonic() + (
            min(remaining / 1000.0 + 0.1, MAX_RATE_LIMIT_WAIT_SECONDS)
            if remaining > 0
            else 0.0
        )

    def _drop_session(self) -> None:
        """Forget the current session, so that the next call starts a new one."""
        self._session_token = ""
        self._session_established_at = 0.0

    async def _active_session(self) -> tuple[str, str]:
        age = time.monotonic() - self._session_established_at
        if not self._session_token or age >= SESSION_LIFETIME_SECONDS:
            await self._establish_session()
        # Kept apart from establishing the session, so that a read given up
        # during the wait leaves the rest of it to whichever call comes next.
        if (remaining := self._wait_until - time.monotonic()) > 0:
            await asyncio.sleep(remaining)
        return self._session_token, self._session_secret

    async def _read(self, endpoint: str, request_json: str) -> list[dict[str, Any]]:
        """Call an endpoint that changes nothing, giving way to any command.

        If a command turns up while the hub is slow to answer, this read is given
        up and asked again after it. Only reads may go through here, since that
        repeats them.
        """
        while True:
            await self._no_command.wait()
            async with self._session_lock:
                if not self._no_command.is_set():
                    # A command came along while we waited for the lock.
                    continue
                try:
                    async with asyncio.timeout(None) as self._read_scope:
                        return await self._request(endpoint, request_json)
                except TimeoutError:
                    # Only a command sets a deadline on this scope. The hub's own
                    # timeouts arrive as HubUnreachableError.
                    continue
                finally:
                    self._read_scope = None

    async def _command(self, endpoint: str, request_json: str) -> list[dict[str, Any]]:
        """Call an endpoint that changes something, ahead of any read.

        Commands keep their order among themselves: a stop must not overtake an
        open that hasn't been sent yet. Once started, a command is never cut short.
        """
        self._commands += 1
        self._no_command.clear()
        if self._read_scope is not None and not self._read_scope.expired():
            deadline = asyncio.get_running_loop().time() + COMMAND_GRACE_SECONDS
            already = self._read_scope.when()
            if already is None or deadline < already:
                self._read_scope.reschedule(deadline)
        try:
            async with self._session_lock:
                return await self._request(endpoint, request_json)
        finally:
            self._commands -= 1
            if not self._commands:
                self._no_command.set()

    async def _request(self, endpoint: str, request_json: str) -> list[dict[str, Any]]:
        """POST an encrypted, signed request; retry once if the session was rejected.

        Only for `_read` and `_command`, which hold `_session_lock` around it - a
        multi-device hub shares this one client/session across several
        coordinators that poll independently, and the session-negotiation state
        above isn't safe for concurrent use.
        """
        secret = self._credentials.control_secret

        for attempt_is_retry in (False, True):
            session_token, session_secret = await self._active_session()
            timestamp = int(time.time() * 1000)
            encrypted = encrypt_control(secret, str(timestamp), request_json)
            signing_input = f"{timestamp}:{encrypted}"
            body = {
                "bsid": self._credentials.hub_id,
                "sessionId": session_token,
                "time": timestamp,
                "data": encrypted,
                "processId": "0",
                "sessionSig": sign_hmac(session_secret, signing_input),
                "phoneSig": sign_hmac(secret, signing_input),
                "isEncrypted": True,
            }
            try:
                async with self._http.post(
                    f"{self._base_url}/{endpoint}",
                    headers=CONTROL_HEADERS,
                    json=body,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as response:
                    if response.status == 403:
                        self._drop_session()
                        if attempt_is_retry:
                            break
                        continue
                    if response.status != 200:
                        # A restarted hub no longer knows this session. Don't
                        # keep offering it until it would have expired.
                        self._drop_session()
                        body_text = await response.text()
                        raise HubUnreachableError(
                            f"{endpoint} HTTP {response.status}: {body_text[:120]}"
                        )
                    reply = await response.json(content_type=None)
                    messages = json.loads(reply.get("messages") or "[]")
            except TimeoutError as err:
                raise HubUnreachableError(f"timed out calling {endpoint}") from err
            except aiohttp.ClientError as err:
                raise HubUnreachableError(
                    f"could not reach hub at {self._host}: {err}"
                ) from err
            except (AttributeError, TypeError, ValueError) as err:
                raise HubUnreachableError(
                    f"hub sent a reply to {endpoint} that could not be understood"
                ) from err

            return messages if isinstance(messages, list) else []

        raise AuthenticationError(
            f"{endpoint} rejected even after re-establishing a session"
        )


def _raise_for_error(message: dict[str, Any]) -> None:
    try:
        body = json.loads(message.get("data", "{}"))
    except ValueError:
        body = {}
    raise HubCommandError(
        body.get("code", "?"), body.get("description", "unknown error")
    )
