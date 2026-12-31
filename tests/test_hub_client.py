"""Tests for HubClient's calls, against a scripted stand-in for the hub.

Nothing here reaches a network: `FakeHub` replaces the HTTP session and answers
each request from a list, so what the client does with a slow, restarted or
confused hub can be checked without one.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any, Self
from unittest.mock import patch

import aiohttp
import pytest

from bnd_garage_client.client import HubClient
from bnd_garage_client.const import (
    CMD_CLOSE,
    CMD_OPEN,
    CMD_STOP,
    MAX_RATE_LIMIT_WAIT_SECONDS,
)
from bnd_garage_client.crypto import decrypt_control
from bnd_garage_client.errors import (
    AuthenticationError,
    HubCommandError,
    HubUnreachableError,
)
from bnd_garage_client.models import Credentials, DoorState, HubStatus
from bnd_garage_client.pairing import PairingSession
from bnd_garage_client.sdk_protocol import SdkConnection

CREDENTIALS = Credentials(
    hub_id="hub1",
    phone_id="phone1",
    phone_password="phone-password",
    control_secret="control-secret",
    user_password="user-password",
    devices=("door1",),
    rsa_key_der_b64="rsa-key",
    sdk_phone_password="sdk-password",
    sdk_secret="sdk-secret",
)
CONNECTED = {"sessionId": "session", "sessionSecret": "secret", "data": {}}


class Reply:
    """One scripted HTTP response."""

    def __init__(self, body: Any = None, status: int = 200) -> None:
        self.status = status
        self._body = body

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def text(self) -> str:
        return str(self._body)

    async def json(self, content_type: str | None = None) -> Any:
        if isinstance(self._body, str):
            return json.loads(self._body)
        return self._body


class FakeHub:
    """Stands in for aiohttp.ClientSession, answering from a script."""

    def __init__(self, *script: Reply | Exception) -> None:
        self._script = list(script)
        self.endpoints: list[str] = []

    def post(self, url: str, **_: object) -> Reply:
        self.endpoints.append(url.split("/app/", 1)[1])
        answer = self._script.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def messages(*items: dict[str, Any]) -> Reply:
    """Build the double-encoded reply every endpoint but `connect` gives."""
    return Reply({"messages": json.dumps(list(items))})


def message(data: Any, state: int = 0) -> dict[str, Any]:
    """Build one message, with its payload as a JSON string."""
    return {"processState": state, "data": json.dumps(data)}


def door(device_id: str | None, position: int) -> dict[str, Any]:
    """Build one `devices/fetch` entry."""
    entry: dict[str, Any] = {"device": {"position": position, "rate": 0}}
    if device_id is not None:
        entry["deviceId"] = device_id
    return entry


def run[T](hub: FakeHub, call: Callable[[HubClient], Awaitable[T]]) -> T:
    """Run one client call against the scripted hub, without really waiting."""

    async def _run() -> T:
        client = HubClient("192.0.2.10", CREDENTIALS, session=hub)  # type: ignore[arg-type]
        return await call(client)

    return asyncio.run(_run())


@pytest.fixture(autouse=True)
def slept() -> Any:
    """Record the client's waits instead of sitting through them."""
    waits: list[float] = []

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)

    with patch("bnd_garage_client.client.asyncio.sleep", _sleep):
        yield waits


def status(client: HubClient) -> Awaitable[HubStatus]:
    """Ask for the one door's status."""
    return client.get_status("door1")


def test_status_is_read_from_the_reply() -> None:
    """Test an ordinary status reply."""
    hub = FakeHub(
        Reply(CONNECTED), messages(message({"devices": [door("door1", 100)]}))
    )
    assert run(hub, status).state is DoorState.OPEN


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(messages(), id="no-messages"),
        pytest.param(messages(message({"devices": []})), id="no-devices"),
        pytest.param(messages(message({}, state=-1)), id="hub-error"),
        pytest.param(messages(message({}, state=1)), id="still-processing"),
        pytest.param(messages(message(None)), id="null-data"),
    ],
)
def test_reply_without_a_status_is_an_error(reply: Reply) -> None:
    """Test a reply with no door in it isn't passed off as a door's status."""
    with pytest.raises(HubUnreachableError):
        run(FakeHub(Reply(CONNECTED), reply), status)


def test_missing_position_is_unknown() -> None:
    """Test a door that reports no position has an unknown state."""
    entry = {"deviceId": "door1", "device": {"position": None, "rate": None}}
    hub = FakeHub(Reply(CONNECTED), messages(message({"devices": [entry]})))
    assert run(hub, status).state is DoorState.UNKNOWN


def test_removed_door_does_not_show_the_other_doors_state() -> None:
    """Test the one door left on a hub isn't taken for the one that was removed."""

    async def _run(*known: str) -> HubStatus:
        hub = FakeHub(
            Reply(CONNECTED), messages(message({"devices": [door("door1", 100)]}))
        )
        credentials = replace(CREDENTIALS, devices=known)
        client = HubClient("192.0.2.10", credentials, session=hub)  # type: ignore[arg-type]
        return await client.get_status("door2")

    with pytest.raises(HubUnreachableError):
        asyncio.run(_run("door1", "door2"))
    # With only one door known there is nothing to mix it up with.
    assert asyncio.run(_run("door2")).state is DoorState.OPEN


def test_status_picks_the_requested_door() -> None:
    """Test one door's state is never reported as another's."""
    both = {"devices": [door("door2", 0), door("door1", 100)]}
    hub = FakeHub(Reply(CONNECTED), messages(message(both)))
    assert run(hub, status).state is DoorState.OPEN

    others = {"devices": [door("door2", 0), door("door3", 0)]}
    hub = FakeHub(Reply(CONNECTED), messages(message(others)))
    with pytest.raises(HubUnreachableError):
        run(hub, status)


@pytest.mark.parametrize("device_id", ["other-form-of-the-id", None])
def test_status_accepts_a_lone_door_whatever_its_id(device_id: str | None) -> None:
    """Test a single entry is taken as the answer to the question asked."""
    hub = FakeHub(
        Reply(CONNECTED), messages(message({"devices": [door(device_id, 100)]}))
    )
    assert run(hub, status).state is DoorState.OPEN


@pytest.mark.parametrize(
    "script",
    [
        pytest.param([Reply("<html>starting up</html>")], id="connect-not-json"),
        pytest.param([Reply({"error": "busy"})], id="connect-without-session"),
        pytest.param([Reply(None)], id="connect-empty"),
        pytest.param([Reply(CONNECTED), Reply("<html></html>")], id="call-not-json"),
        pytest.param([Reply(CONNECTED), Reply(None)], id="call-empty"),
        pytest.param([Reply(CONNECTED), Reply({"messages": "{"})], id="call-cut-off"),
        pytest.param(
            [Reply(CONNECTED), messages({"processState": 0, "data": "{"})],
            id="data-cut-off",
        ),
    ],
)
def test_garbled_reply_is_reported_as_unreachable(script: list[Reply]) -> None:
    """Test a reply that makes no sense raises this client's own error."""
    with pytest.raises(HubUnreachableError):
        run(FakeHub(*script), status)


def test_rate_limit_is_honoured(slept: list[float]) -> None:
    """Test a short wait asked for by the hub is respected."""
    soon = int(time.time() * 1000) + 2000
    connected = {**CONNECTED, "data": {"userAccess": {"nextAccess": soon}}}
    hub = FakeHub(Reply(connected), messages(message({"devices": [door("door1", 0)]})))
    run(hub, status)
    assert slept == [pytest.approx(2.1, abs=0.5)]


def test_rate_limit_wait_is_capped(slept: list[float]) -> None:
    """Test a hub whose clock is a day ahead doesn't stall every call for a day."""
    tomorrow = int(time.time() * 1000) + 86_400_000
    connected = {**CONNECTED, "data": {"userAccess": {"nextAccess": tomorrow}}}
    hub = FakeHub(Reply(connected), messages(message({"devices": [door("door1", 0)]})))
    assert run(hub, status).state is DoorState.CLOSED
    assert slept == [pytest.approx(MAX_RATE_LIMIT_WAIT_SECONDS, abs=0.5)]


@pytest.mark.parametrize(
    "follow_up",
    [
        pytest.param([TimeoutError()], id="timeout"),
        pytest.param([aiohttp.ClientConnectionError("gone")], id="dropped"),
        pytest.param([Reply(status=403), Reply(status=403)], id="session-rejected"),
    ],
)
def test_accepted_command_is_not_reported_as_failed(
    follow_up: list[Reply | Exception],
) -> None:
    """Test losing the hub after it took the command isn't a failed command."""
    hub = FakeHub(Reply(CONNECTED), messages(message({}, state=1)), *follow_up)
    run(hub, lambda client: client.close_door("door1"))
    assert hub.endpoints.count("res/action") == 1


def test_command_rejected_in_the_follow_up_is_raised() -> None:
    """Test the hub's own refusal still reaches the caller."""
    refusal = message({"code": 5, "description": "locked out"}, state=-1)
    hub = FakeHub(Reply(CONNECTED), messages(message({}, state=1)), messages(refusal))
    with pytest.raises(HubCommandError, match="locked out"):
        run(hub, lambda client: client.open_door("door1"))


@pytest.mark.parametrize(
    "failure", [TimeoutError(), aiohttp.ServerDisconnectedError(), Reply(status=500)]
)
def test_command_is_not_repeated_after_an_unclear_failure(
    failure: Reply | Exception,
) -> None:
    """Test a door command that may have arrived is never sent again."""
    hub = FakeHub(Reply(CONNECTED), failure)
    with pytest.raises(HubUnreachableError):
        run(hub, lambda client: client.open_door("door1"))
    assert hub.endpoints == ["connect", "res/action"]


def test_new_session_after_the_hub_restarts() -> None:
    """Test an unfamiliar error drops the session rather than reusing it."""
    hub = FakeHub(
        Reply(CONNECTED),
        Reply("unknown session", status=500),
        Reply(CONNECTED),
        messages(message({"devices": [door("door1", 0)]})),
    )

    async def _poll_twice(client: HubClient) -> HubStatus:
        with pytest.raises(HubUnreachableError):
            await client.get_status("door1")
        return await client.get_status("door1")

    assert run(hub, _poll_twice).state is DoorState.CLOSED
    assert hub.endpoints.count("connect") == 2


def test_rejected_credentials_are_an_authentication_error() -> None:
    """Test a refused connect is told apart from an unreachable hub."""
    with pytest.raises(AuthenticationError):
        run(FakeHub(Reply(status=403)), status)


def test_fresh_session_rejected_too_is_an_authentication_error() -> None:
    """Test a hub that takes the connect but no call isn't called unreachable."""
    rejected = Reply(status=403)
    hub = FakeHub(Reply(CONNECTED), rejected, Reply(CONNECTED), rejected)
    with pytest.raises(AuthenticationError):
        run(hub, status)


class DoorHub:
    """A hub that can take its time, recording what reached it and when.

    `slow` holds, per endpoint, how long each next request takes to answer.
    """

    def __init__(self, **slow: list[float]) -> None:
        self.slow = slow
        self.commands: list[tuple[int, float]] = []
        self.calls: list[str] = []
        self.answered: list[str] = []
        self.at_once = 0
        self.most_at_once = 0
        self.connected: dict[str, Any] = CONNECTED

    def post(self, url: str, json: dict[str, Any], **_: object) -> SlowReply:
        return SlowReply(self, url.split("/")[-1], json)


class SlowReply(Reply):
    """A reply that arrives when the hub gets round to it."""

    def __init__(self, hub: DoorHub, name: str, body: dict[str, Any]) -> None:
        super().__init__()
        self._hub, self._name, self._request = hub, name, body

    async def __aenter__(self) -> Self:
        hub, loop = self._hub, asyncio.get_running_loop()
        hub.calls.append(self._name)
        state = 0
        if self._name == "action":
            request = json.loads(
                decrypt_control(
                    CREDENTIALS.control_secret,
                    str(self._request["time"]),
                    self._request["data"],
                )
            )
            hub.commands.append((request["action"]["cmd"], loop.time()))
            state = 1
        delays = hub.slow.get(self._name, [])
        hub.at_once += 1
        hub.most_at_once = max(hub.most_at_once, hub.at_once)
        try:
            await REAL_SLEEP(delays.pop(0) if delays else 0)
        finally:
            hub.at_once -= 1
        hub.answered.append(self._name)
        self._body = (
            hub.connected
            if self._name == "connect"
            else {
                "messages": json.dumps(
                    [message({"devices": [door("door1", 0)]}, state=state)]
                )
            }
        )
        return self


REAL_SLEEP = asyncio.sleep
HANGS = 15.0


class FastLoop(asyncio.SelectorEventLoop):
    """An event loop whose clock jumps to the next timer, so nothing waits."""

    def __init__(self) -> None:
        super().__init__()
        self._now = 0.0

    def time(self) -> float:
        return self._now

    def _run_once(self) -> None:
        if not self._ready and self._scheduled:
            self._now = max(self._now, self._scheduled[0].when())
        super()._run_once()  # type: ignore[misc]


def simulate(
    hub: DoorHub, scenario: Callable[[HubClient], Awaitable[None]]
) -> HubClient:
    """Run a scenario against a slow hub, on a clock that needs no waiting."""

    async def _run() -> HubClient:
        client = HubClient("192.0.2.10", CREDENTIALS, session=hub)  # type: ignore[arg-type]
        await scenario(client)
        return client

    with (
        asyncio.Runner(loop_factory=FastLoop) as runner,
        patch("bnd_garage_client.client.asyncio.sleep", REAL_SLEEP),
        patch(
            "bnd_garage_client.client.time.monotonic",
            lambda: 1000 + runner.get_loop().time(),
        ),
    ):
        return runner.run(_run())


@pytest.mark.parametrize(
    ("slow", "within"),
    [
        pytest.param({"fetch": [HANGS]}, 2.0, id="status-hangs"),
        pytest.param({"connect": [HANGS]}, 2.0, id="connect-hangs"),
        pytest.param({"fetch": [HANGS, HANGS, HANGS]}, 2.0, id="hub-stays-slow"),
        pytest.param({"fetch": [0.3]}, 0.4, id="healthy-hub"),
    ],
)
def test_stop_does_not_wait_out_a_slow_status_request(
    slow: dict[str, list[float]], within: float
) -> None:
    """Test a stop pressed while status requests are pending gets through."""
    hub = DoorHub(**slow)

    async def _scenario(client: HubClient) -> None:
        polls = [asyncio.create_task(client.get_status("door1")) for _ in range(3)]
        await REAL_SLEEP(0.1)
        pressed = asyncio.get_running_loop().time()
        await client.stop_door("door1")
        ((command, sent),) = hub.commands
        assert command == CMD_STOP
        assert sent - pressed <= within
        # The polls that gave way are answered in the end, not failed.
        for poll in polls:
            assert (await poll).state is DoorState.CLOSED

    simulate(hub, _scenario)
    assert hub.most_at_once == 1


def test_healthy_read_is_not_cut_short_by_a_command() -> None:
    """Test a command waits for an answer that is about to arrive."""
    hub = DoorHub(fetch=[0.9])

    async def _scenario(client: HubClient) -> None:
        poll = asyncio.create_task(client.get_status("door1"))
        await REAL_SLEEP(0.1)
        await client.stop_door("door1")
        await poll

    simulate(hub, _scenario)
    assert hub.calls.count("fetch") == 1


def test_commands_keep_their_order_and_are_sent_once() -> None:
    """Test a stop can't overtake the open before it, which would then still run."""
    hub = DoorHub(fetch=[HANGS], action=[5.0, 5.0, 5.0])

    async def _scenario(client: HubClient) -> None:
        poll = asyncio.create_task(client.get_status("door1"))
        await REAL_SLEEP(0.1)
        commands = []
        for command in (client.open_door, client.stop_door, client.close_door):
            commands.append(asyncio.create_task(command("door1")))
            await REAL_SLEEP(0.1)
        await asyncio.gather(poll, *commands)

    simulate(hub, _scenario)
    assert [command for command, _ in hub.commands] == [CMD_OPEN, CMD_STOP, CMD_CLOSE]
    assert hub.most_at_once == 1


def test_stop_during_the_follow_up_of_a_slow_open() -> None:
    """Test the wait for an open's outcome gives way without repeating the open."""
    hub = DoorHub(messages=[HANGS])

    async def _scenario(client: HubClient) -> None:
        opening = asyncio.create_task(client.open_door("door1"))
        await REAL_SLEEP(2.0)
        pressed = asyncio.get_running_loop().time()
        await client.stop_door("door1")
        assert hub.commands[-1][1] - pressed <= 2.0
        await opening

    simulate(hub, _scenario)
    assert [command for command, _ in hub.commands] == [CMD_OPEN, CMD_STOP]


def test_read_given_up_while_connecting_leaves_no_half_session() -> None:
    """Test the command that takes over sets up a session of its own."""
    hub = DoorHub(connect=[HANGS])

    async def _scenario(client: HubClient) -> None:
        poll = asyncio.create_task(client.get_status("door1"))
        await REAL_SLEEP(0.1)
        await client.stop_door("door1")
        await poll

    simulate(hub, _scenario)
    assert hub.calls[:3] == ["connect", "connect", "action"]
    assert hub.calls.count("connect") == 2


def test_wait_asked_for_by_the_hub_is_kept_by_the_command() -> None:
    """Test cutting a read short doesn't skip the wait the hub asked for."""
    hub = DoorHub()
    soon = int(time.time() * 1000) + 5000
    hub.connected = {**CONNECTED, "data": {"userAccess": {"nextAccess": soon}}}

    async def _scenario(client: HubClient) -> None:
        poll = asyncio.create_task(client.get_status("door1"))
        await REAL_SLEEP(0.1)
        await client.stop_door("door1")
        assert hub.commands[0][1] == pytest.approx(5.1, abs=1.0)
        await poll

    simulate(hub, _scenario)
    assert hub.calls.count("connect") == 1


def test_cancelled_calls_leave_the_client_usable() -> None:
    """Test a command or read that is cancelled doesn't block those after it."""
    hub = DoorHub(fetch=[HANGS], action=[HANGS])

    async def _scenario(client: HubClient) -> None:
        for call in (client.get_status("door1"), client.open_door("door1")):
            task = asyncio.create_task(call)
            await REAL_SLEEP(1.5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert (await client.get_status("door1")).state is DoorState.CLOSED

    simulate(hub, _scenario)
    assert [command for command, _ in hub.commands] == [CMD_OPEN]


def test_secrets_stay_out_of_repr() -> None:
    """Test printing credentials doesn't give away control of the door."""
    connection = SdkConnection(
        session=None,  # type: ignore[arg-type]
        ssl_context=None,  # type: ignore[arg-type]
        host="192.0.2.10",
        hub_id="hub1",
        phone_id="phone1",
        rsa_key_der_b64="rsa-key",
        secret="sdk-secret",
    )
    shown = repr(CREDENTIALS) + repr(connection)
    for secret in ("password", "control-secret", "rsa-key", "sdk-secret"):
        assert f"{secret}'" not in shown
    assert "hub1" in shown


def _pair(discovered: Reply) -> Credentials:
    """Pair with a hub whose auth reply names only the first of its doors."""
    hub = FakeHub(Reply(CONNECTED), discovered)

    async def _run() -> Credentials:
        session = PairingSession(hub, "192.0.2.10")  # type: ignore[arg-type]
        with (
            patch("bnd_garage_client.pairing.read_hub_id", return_value="hub1"),
            patch.object(
                session, "_register_with_cloud", return_value=("pw", "secret", "user1")
            ),
            patch.object(session, "_verify_credentials"),
            patch.object(session, "_upgrade_signing_key"),
            patch.object(
                session,
                "_authenticate_pairing_session",
                return_value=("key", ("door1",)),
            ),
            patch.object(session, "_clear_password_expiry", return_value=(True, ())),
        ):
            return await session.pair("code", "password")

    return asyncio.run(_run())


def test_pairing_finds_every_door() -> None:
    """Test the hub's full list completes the one door the auth reply names."""
    both = message({"devices": [door("door1", 0), door("door2", 0)]})
    assert _pair(messages(both)).devices == ("door1", "door2")


def test_pairing_survives_a_failed_door_list() -> None:
    """Test the extra request is best effort: the known door still pairs."""
    assert _pair(Reply(status=500)).devices == ("door1",)
