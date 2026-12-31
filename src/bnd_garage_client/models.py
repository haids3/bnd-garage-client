"""Data types shared across the client."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


@dataclass(frozen=True, kw_only=True)
class Credentials:
    """Long-lived credentials for a paired phone, used on every runtime call.

    The hub's SDK-side fields (`rsa_key_der_b64`/`sdk_phone_password`/
    `sdk_secret`) are optional and default to empty: entries paired before
    those fields existed only support the control API (open/close/stop/
    status), not the SDK protocol's wider RPC surface. Re-pairing populates
    them.

    The secret fields are left out of `repr()`, so that logging a Credentials
    object by accident doesn't give away control of the door.
    """

    hub_id: str
    phone_id: str
    phone_password: str = field(repr=False)
    control_secret: str = field(repr=False)
    """The secret issued during initial cloud registration.

    A newer secret is derived later in the pairing flow via an ECDH exchange,
    but the hub only ever accepts *this* original value for signing/
    encrypting runtime control calls - passing the ECDH-derived value instead
    makes the hub reject every call with a generic security error.
    """
    user_password: str = field(repr=False)
    devices: tuple[str, ...]
    """Every device ID this phone has access to under the paired hub - a hub
    with multiple door openers grants one set of credentials control over
    all of them, distinguished per-call by which device ID is passed."""
    rsa_key_der_b64: str = field(default="", repr=False)
    """Base64 PKCS8 DER-encoded RSA private key registered with the hub
    during pairing's key-upgrade step. Required to sign any SDK-protocol
    call (`sdk_client.py`) made after the pairing session ends - empty for
    credentials paired before SDK-protocol support existed."""
    sdk_phone_password: str = field(default="", repr=False)
    """The phone password the SDK protocol's `auth` RPC expects, set once
    during pairing's key-upgrade step. Distinct from `phone_password`, which
    is the control API's own credential."""
    sdk_secret: str = field(default="", repr=False)
    """AES key material for the SDK protocol - the ECDH-upgraded secret from
    pairing's key-upgrade step, distinct from `control_secret`. Required
    alongside `rsa_key_der_b64` to make any SDK-protocol call."""
    user_id: str = ""
    """This account's own user ID, returned by cloud registration during
    pairing. Some SDK-protocol RPCs (e.g. getNotificationHistory) require
    the *registering* user's ID specifically - the hub has other user
    entries too (e.g. a pseudo-user per physical wall button) that a naive
    "pick any user ID" approach can silently match instead."""


class DoorState(StrEnum):
    """Coarse door state as reported by the hub."""

    OPEN = "open"
    CLOSED = "closed"
    MOVING = "moving"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


@dataclass(frozen=True, kw_only=True)
class PresetAction:
    """A named, hub-configured partial-open position (e.g. "Pet", "Parcel").

    Both the label and the position it drives to are set by the user in the
    vendor app and can change at any time - treat this as a live snapshot,
    not something to cache by name.
    """

    command: int
    label: str


@dataclass(frozen=True, kw_only=True)
class ToggleState:
    """A binary hub feature (currently: the hub light) and its live state.

    The hub represents a toggle as a single slot that lists whichever
    command would flip it to the opposite state - there's no independent
    "on" and "off" entry, just one entry that alternates.
    """

    command: int
    is_on: bool


@dataclass(frozen=True, kw_only=True)
class ActivityLogEntry:
    """The hub's own record of the most recent action and who performed it.

    `text` already comes fully formed from the hub with attribution baked in
    (e.g. "Light off by HomeAssistant", "Closed by Phone 1" for a real phone) -
    there's no separate attribution field to decode.
    """

    text: str
    log_id: int
    """Unique per entry - compare against a previously seen value to detect
    a genuinely new entry, since repeated polls return the same one."""
    logged_at: int
    """Unix ms timestamp, per the hub's own clock."""
    alert: int
    """0 in every entry seen so far; presumably a nonzero fault/alert code
    in some other circumstance, unconfirmed."""


@dataclass(frozen=True, kw_only=True)
class NotificationEntry:
    """One entry from the hub's SDK-protocol notification history.

    Distinct from `ActivityLogEntry`: that one is the control API's single
    "most recent action" summary bundled into every status fetch, this is
    the SDK protocol's full history, one call, of everything the hub has
    ever notified this account about.
    """

    sent: bool
    """Whether the hub actually delivered this notification (vs. logging it
    without sending, e.g. because it was outside a configured time window)."""
    text: str
    """Already fully formed by the hub - no separate fields to decode."""
    time: int
    """Unix ms timestamp, per the hub's own clock."""


@dataclass(frozen=True, kw_only=True)
class HubInfo:
    """The hub's own identity/network info, from the control API's
    `app/res/base/info` - an older, differently-shaped response than the
    SDK protocol's `HubInfo`-named RPC result (human-readable string keys
    like "Hub Name" rather than camelCase field names).
    """

    name: str
    ap_name: str
    """The hub's own WiFi access-point name, e.g. for hotspot-based setup."""
    serial_number: str
    """Derived client-side as `ap_name` minus its first 3 characters - the
    hub itself doesn't report this as a separate field over this endpoint."""
    version: str
    firmware: str
    timezone: str
    saved_network: str
    ip_address: str
    mac_address: str
    wifi_signal: str


@dataclass(frozen=True, kw_only=True)
class WifiSample:
    """One point from the control API's WiFi signal history."""

    at: int
    """Unix ms timestamp, per the hub's own clock."""
    signal_dbm: int


@dataclass(frozen=True, kw_only=True)
class HubStatus:
    """A snapshot of everything the hub reports for the door in one call."""

    state: DoorState
    position: int
    """0 = fully closed, 100 = fully open."""
    rate: float
    """Positive while opening, negative while closing, 0 when stationary."""
    name: str = ""
    presets: tuple[PresetAction, ...] = ()
    light: ToggleState | None = None
    """None if the hub doesn't advertise a light control at all."""
    auxiliary: ToggleState | None = None
    """The auxiliary relay toggle. None if the hub doesn't advertise one at
    all - not the same as it having no observable effect, which turned out
    to be a hub-side 0-second output-duration setting, not a broken relay."""
    activity: ActivityLogEntry | None = None
    """None if the hub doesn't report a log entry at all."""
    remote_control_lockout: ToggleState | None = None
    """Locks out physical remotes/wall buttons - same toggle-slot mechanism
    as `light`/`auxiliary`, not a separate status field. None if the hub
    doesn't advertise it at all. Has no effect on app-protocol control."""
    phone_lockout: ToggleState | None = None
    """Locks out app-protocol control (open/close/stop/etc) - status reads
    still work regardless. Same toggle-slot mechanism as `light`/
    `auxiliary`. None if the hub doesn't advertise it at all."""


def status_from_raw(
    *,
    position: int,
    rate: float,
    name: str = "",
    presets: tuple[PresetAction, ...] = (),
    light: ToggleState | None = None,
    auxiliary: ToggleState | None = None,
    activity: ActivityLogEntry | None = None,
    remote_control_lockout: ToggleState | None = None,
    phone_lockout: ToggleState | None = None,
) -> HubStatus:
    """Classify a coarse DoorState from the hub's raw position/rate pair."""
    if rate != 0:
        state = DoorState.MOVING
    elif position < 0:
        state = DoorState.UNKNOWN
    elif position == 0:
        state = DoorState.CLOSED
    elif position == 100:
        state = DoorState.OPEN
    else:
        state = DoorState.PARTIAL
    return HubStatus(
        state=state,
        position=position,
        rate=rate,
        name=name,
        presets=presets,
        light=light,
        auxiliary=auxiliary,
        activity=activity,
        remote_control_lockout=remote_control_lockout,
        phone_lockout=phone_lockout,
    )
