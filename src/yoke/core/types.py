"""Shared vocabulary of the yoke control plane.

Everything here is pure data. The wire representations live in
``frames.py``; the behavior lives in ``node.py``. See
doc/design/PROTOCOL.md for the normative definitions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

PROTOCOL_VERSION = 1
CONTROL_GROUP = "239.121.111.107"
CONTROL_PORT = 9753
MAX_FRAME_BYTES = 1200
MAX_SEQUENCE = (1 << 63) - 1
SEQUENCE_RESERVATION = 4096
MAX_JSON_DEPTH = 32

ANN_INTERVAL = 2.0
ANN_JITTER = 0.25  # +/- fraction of ANN_INTERVAL
PEER_TIMEOUT = 6.5
RETRY_BACKOFF_BASE = 1.0
RETRY_BACKOFF_CAP = 30.0
CLI_RETRIES = 5
CLI_DEADLINE = 10.0
INTENT_CACHE_TTL = 24 * 3600.0
SUPPRESSION_MIN = 0.2
SUPPRESSION_MAX = 1.2
NS_PER_S = 1_000_000_000
# Sequence numbers are Unix nanoseconds (ADR 0007): fine enough that a
# burst of frames never collides within one origin, and consistent
# between agents (which derive the floor from the seconds clock via
# integer math) and the CLI (time.time_ns). A frame claiming a seq more
# than SEQ_FUTURE_MARGIN_S seconds ahead of the receiver's clock is
# rejected so a spoofed high-water cannot permanently mute a real origin
# (ADR 0010).
SEQ_FUTURE_MARGIN_S = 3600
# A restart floor may advance past the durable reservation by at most this
# much wall-clock time (ADR 0023): one boot with a far-future clock cannot
# persist a reservation that peers reject as future. Frames advance the
# sequence by one nanosecond, so 60 s still clears >10^10 later frames.
SEQ_FLOOR_JUMP_S = 60
# Producer data-plane admission (ADR 0024): a consumer's source address is
# set or changed only after this many consecutive accepted frames from it.
ADMISSION_CONFIRMATIONS = 2
# Bounds on per-origin bookkeeping so a device cycling through distinct
# node ids cannot exhaust memory (ADR 0010). A peer lost or departed for
# longer than PEER_FORGET is dropped; the replay/rejection/intent maps
# are FIFO-capped at MAX_TRACKED entries (the currently paired producer
# is never evicted).
PEER_FORGET = 300.0
MAX_TRACKED = 4096

NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")

Version = tuple[int, str]
VERSION_ZERO: Version = (0, "")

Body = dict[str, Any]


class Role(StrEnum):
    PRODUCER = "producer"
    CONSUMER = "consumer"


class Kind(StrEnum):
    HDMI = "hdmi"
    USB = "usb"


class NodeState(StrEnum):
    IDLE = "idle"
    PENDING = "pending"
    ACTIVE = "active"
    ERROR = "error"


class FrameType(StrEnum):
    ANN = "ann"
    INT = "int"
    ACK = "ack"
    EVT = "evt"
    BYE = "bye"


class DropReason(StrEnum):
    """Counter slugs for dropped inbound frames (PROTOCOL.md)."""

    MALFORMED = "malformed"
    VERSION = "version"
    AUTH = "auth"
    STALE = "stale"
    DUP = "dup"
    OVERSIZE = "oversize"


@dataclass(frozen=True)
class Frame:
    """A decoded, authenticated control frame."""

    type: FrameType
    origin: str
    seq: int
    ts: float
    body: Body


@dataclass(frozen=True)
class Pairing:
    """A consumer's applied pairing. ``producer`` None means unpaired."""

    producer: str | None
    version: Version


MAX_USB_COUNT = 1024
USB_ERROR_CODES: tuple[str, ...] = (
    "ep_in_full",
    "ep_out_full",
    "max_devices",
    "max_ifaces",
    "config_too_large",
    "speed_mismatch",
    "udc_fault",
    "descriptor_limit",
    "import_failed",
    "unbound",
    "other",
)


def _usb_int(value: object, name: str) -> int:
    if type(value) is not int or not 0 <= value <= MAX_USB_COUNT:
        raise ValueError(f"usb.{name} must be an integer in 0..{MAX_USB_COUNT}")
    return value


@dataclass(frozen=True)
class UsbResourceSummary:
    """Bounded USB lane capacity and saturation summary (ADR 0038)."""

    devices: int
    devices_max: int
    omitted: int = 0
    ep_in: int = 0
    ep_in_max: int = 0
    ep_out: int = 0
    ep_out_max: int = 0
    ifaces: int = 0
    ifaces_max: int = 0
    err_code: str | None = None

    def __post_init__(self) -> None:
        _usb_int(self.devices, "devices")
        _usb_int(self.devices_max, "devices_max")
        _usb_int(self.omitted, "omitted")
        _usb_int(self.ep_in, "ep_in")
        _usb_int(self.ep_in_max, "ep_in_max")
        _usb_int(self.ep_out, "ep_out")
        _usb_int(self.ep_out_max, "ep_out_max")
        _usb_int(self.ifaces, "ifaces")
        _usb_int(self.ifaces_max, "ifaces_max")
        if self.err_code is not None and self.err_code not in USB_ERROR_CODES:
            raise ValueError(f"unsupported usb.err_code: {self.err_code!r}")

    def to_wire(self) -> Body:
        """Encode for ``driver_status.usb`` (integers only; omits null err_code)."""
        body: Body = {
            "devices": self.devices,
            "devices_max": self.devices_max,
            "omitted": self.omitted,
            "ep_in": self.ep_in,
            "ep_in_max": self.ep_in_max,
            "ep_out": self.ep_out,
            "ep_out_max": self.ep_out_max,
            "ifaces": self.ifaces,
            "ifaces_max": self.ifaces_max,
        }
        if self.err_code is not None:
            body["err_code"] = self.err_code
        return body

    @classmethod
    def from_wire(cls, value: object) -> UsbResourceSummary | None:
        """Defensively parse ``driver_status.usb``; return None if malformed."""
        if not isinstance(value, dict):
            return None
        raw_err = value.get("err_code")
        err_code: str | None
        if raw_err is None or raw_err == "":
            err_code = None
        elif isinstance(raw_err, str):
            err_code = raw_err if raw_err in USB_ERROR_CODES else "other"
        else:
            return None
        try:
            return cls(
                devices=_usb_int(value.get("devices"), "devices"),
                devices_max=_usb_int(value.get("devices_max"), "devices_max"),
                omitted=_usb_int(value.get("omitted", 0), "omitted"),
                ep_in=_usb_int(value.get("ep_in", 0), "ep_in"),
                ep_in_max=_usb_int(value.get("ep_in_max", 0), "ep_in_max"),
                ep_out=_usb_int(value.get("ep_out", 0), "ep_out"),
                ep_out_max=_usb_int(value.get("ep_out_max", 0), "ep_out_max"),
                ifaces=_usb_int(value.get("ifaces", 0), "ifaces"),
                ifaces_max=_usb_int(value.get("ifaces_max", 0), "ifaces_max"),
                err_code=err_code,
            )
        except ValueError:
            return None


@dataclass(frozen=True)
class DriverStatus:
    """What the media plane reports back to the core."""

    state: NodeState
    detail: str = ""
    usb: UsbResourceSummary | None = None


@dataclass(frozen=True)
class NodeConfig:
    node_id: str
    role: Role
    kind: Kind
    name: str = ""

    def __post_init__(self) -> None:
        if not NODE_ID_RE.fullmatch(self.node_id):
            raise ValueError(f"invalid node id: {self.node_id!r}")
        if not isinstance(self.name, str) or len(self.name) > 64:
            raise ValueError("node name must be a string of at most 64 characters")


@dataclass
class PersistedState:
    """Committed pairing and reserved outbound sequence ceiling (ADR 0012)."""

    seq: int = 0
    pairing: Pairing = field(default_factory=lambda: Pairing(None, VERSION_ZERO))

    def to_json(self) -> Body:
        return {
            "seq": self.seq,
            "pairing": {
                "producer": self.pairing.producer,
                "version": list(self.pairing.version),
            },
        }

    @classmethod
    def from_json(cls, data: Body) -> PersistedState:
        if not isinstance(data, dict) or set(data) != {"seq", "pairing"}:
            raise ValueError("state requires exactly seq and pairing")
        seq = data["seq"]
        if type(seq) is not int or not 0 <= seq <= MAX_SEQUENCE:
            raise ValueError("state seq must be a bounded nonnegative integer")
        pairing = data["pairing"]
        if not isinstance(pairing, dict) or set(pairing) != {"producer", "version"}:
            raise ValueError("state pairing requires producer and version")
        producer = pairing["producer"]
        if producer is not None and (
            not isinstance(producer, str) or not NODE_ID_RE.fullmatch(producer)
        ):
            raise ValueError("state producer must be a node id or null")
        version = pairing["version"]
        if not isinstance(version, list) or len(version) != 2:
            raise ValueError("state version must have two items")
        count, origin = version
        if type(count) is not int or not 0 <= count <= MAX_SEQUENCE:
            raise ValueError("state version count must be a bounded integer")
        if (
            not isinstance(origin, str)
            or (count == 0 and (origin != "" or producer is not None))
            or (count > 0 and not NODE_ID_RE.fullmatch(origin))
        ):
            raise ValueError("state version origin or zero sentinel is invalid")
        return cls(
            seq=seq,
            pairing=Pairing(producer=producer, version=(count, origin)),
        )


def version_key(version: Version) -> tuple[int, str]:
    """Total order for pairing versions: counter, then origin id."""
    return (version[0], version[1])


# --- Effects: what the sans-I/O core asks its shell to do -------------------


@dataclass(frozen=True)
class SendFrame:
    """Sign and multicast a frame authored by this node.

    The core assigns ``seq``; the shell encodes with the site PSK.
    """

    type: FrameType
    seq: int
    body: Body


@dataclass(frozen=True)
class SendRaw:
    """Re-multicast a previously received datagram verbatim.

    No longer emitted by the core: verbatim anti-entropy re-sends
    livelock against replay defense (ADR 0009) — cached intents are
    re-issued as fresh ``SendFrame`` ints instead. Retained because the
    shell supports it and replay tooling may use it deliberately."""

    raw: bytes


@dataclass(frozen=True)
class AttachMedia:
    """Tell the driver to consume the given producer's media parameters."""

    producer: str
    media: Body


@dataclass(frozen=True)
class DetachMedia:
    pass


@dataclass(frozen=True)
class Persist:
    """Save, then feed on_persist_result(request_id, success, now) to Node."""

    state: PersistedState
    request_id: int = 0


LogLevel = Literal["debug", "info", "warning", "error"]


@dataclass(frozen=True)
class Log:
    """A local, unbounded diagnostic line; never put on the wire (ADR 0023)."""

    message: str
    level: LogLevel = "info"


@dataclass(frozen=True)
class Admission:
    """Producer data-plane admission set (ADR 0024).

    Complete replacement set of ``(consumer id, IPv4 source address)``
    pairs, sorted. An empty tuple revokes every admission.
    """

    peers: tuple[tuple[str, str], ...]


Effect = SendFrame | SendRaw | AttachMedia | DetachMedia | Persist | Log | Admission
