"""Explicit, bounded HTTP exposure of pre-rendered telemetry samples.

There is one serving thread and at most one active connection. A small socket
backlog bounds waiting clients, and an absolute deadline bounds both slow
headers and blocked responses. Scrapes never collect or serialize samples.
"""

from __future__ import annotations

import io
import ipaddress
import json
import socket
import threading
import time
from collections.abc import Buffer, Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import TracebackType
from typing import cast
from urllib.parse import parse_qs, urlsplit

from yoke.core.types import NODE_ID_RE, Body
from yoke.telemetry import prometheus
from yoke.telemetry.client import fetch_usb_topology
from yoke.telemetry.demo import demo_usb_topology
from yoke.telemetry.model import DeviceSnapshot, Snapshot
from yoke.telemetry.web_ui import (
    FLEET_JS,
    HTML_CONTENT_TYPE,
    HTML_CSP,
    JS_CONTENT_TYPE,
    render_fleet_html,
)
from yoke.usb_topology import MAX_TOPOLOGY_BYTES

JSON_CONTENT_TYPE = "application/json; charset=utf-8"
# The full bounded fleet expands into several Prometheus series per device.
MAX_METRICS_BYTES = 16 * 1024 * 1024
REQUEST_DEADLINE_SECONDS = 1.0
_FLEET_JS_BYTES = FLEET_JS.encode("utf-8")

TopologyFetcher = Callable[[DeviceSnapshot], Body | None]


@dataclass(frozen=True)
class CachedRepresentations:
    """A coherent pair of immutable representations of one sample."""

    json: bytes
    metrics: bytes


class SnapshotCache:
    """Render on updates and atomically publish a complete cached sample."""

    def __init__(self, initial: Snapshot) -> None:
        self._lock = threading.Lock()
        self.update(initial)

    def update(self, snapshot: Snapshot) -> None:
        """Validate and detach caller-owned mappings before rendering once."""
        detached = Snapshot.from_body(snapshot.to_body())
        representations = CachedRepresentations(
            json=detached.to_json(), metrics=prometheus.render(detached)
        )
        if len(representations.metrics) > MAX_METRICS_BYTES:
            raise ValueError("telemetry metrics exceed response size limit")
        with self._lock:
            self._snapshot = detached
            self._representations = representations

    def snapshot(self) -> Snapshot:
        """Return a detached model; callers cannot mutate the cached sample."""
        with self._lock:
            snapshot = self._snapshot
        return Snapshot.from_body(snapshot.to_body())

    def representations(self) -> CachedRepresentations:
        """Return cached bytes without encoding, rendering, or source reads."""
        with self._lock:
            return self._representations

    def current(self) -> tuple[Snapshot, CachedRepresentations]:
        """Return the active immutable snapshot and cached bytes atomically."""
        with self._lock:
            return self._snapshot, self._representations


def fallback_usb_topology(device: DeviceSnapshot, *, reason: str) -> Body:
    """Build a schema_version=1 YWP/1 fallback when LAN admin :9755 is unreachable."""
    if device.usb is not None:
        summary: Body = {
            "devices": device.usb.devices,
            "devices_max": device.usb.devices_max,
            "omitted": device.usb.omitted,
            "ep_in": device.usb.ep_in,
            "ep_in_max": device.usb.ep_in_max,
            "ep_out": device.usb.ep_out,
            "ep_out_max": device.usb.ep_out_max,
            "ifaces": device.usb.ifaces,
            "ifaces_max": device.usb.ifaces_max,
            "err_code": device.usb.err_code,
            "error": device.driver_detail if device.usb.err_code else None,
        }
    else:
        summary = {
            "devices": 0,
            "devices_max": 0,
            "omitted": 0,
            "ep_in": 0,
            "ep_in_max": 0,
            "ep_out": 0,
            "ep_out_max": 0,
            "ifaces": 0,
            "ifaces_max": 0,
            "err_code": None,
            "error": None,
        }
    errors: list[Body] = []
    if device.usb is not None and device.usb.err_code is not None:
        errors.append(
            {
                "busid": device.node_id,
                "err_code": device.usb.err_code,
                "message": device.driver_detail or device.usb.err_code,
            }
        )
    errors.append(
        {
            "busid": device.node_id,
            "err_code": "other",
            "message": reason,
        }
    )
    return {
        "schema_version": 1,
        "role": "device" if device.role == "producer" else "computer",
        "node_id": device.node_id,
        "source": "ywp-fallback",
        "summary": summary,
        "roots": [],
        "errors": errors,
    }


def _encode_topology_json(payload: Body) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


class _Deadline:
    def __init__(self, connection: socket.socket) -> None:
        self.connection = connection
        self.expires = time.monotonic() + REQUEST_DEADLINE_SECONDS

    def apply(self) -> None:
        remaining = self.expires - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("telemetry HTTP request deadline exceeded")
        self.connection.settimeout(remaining)


class _Reader(io.RawIOBase):
    def __init__(self, deadline: _Deadline) -> None:
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer, /) -> int:
        self._deadline.apply()
        return self._deadline.connection.recv_into(buffer)


class _Writer(io.BufferedIOBase):
    def __init__(self, deadline: _Deadline) -> None:
        self._deadline = deadline

    def writable(self) -> bool:
        return True

    def write(self, buffer: Buffer, /) -> int:
        self._deadline.apply()
        self._deadline.connection.sendall(buffer)
        return memoryview(buffer).nbytes


class _Server(HTTPServer):
    request_queue_size = 4

    def __init__(
        self,
        address: tuple[str, int],
        cache: SnapshotCache,
        *,
        topology_fetcher: TopologyFetcher | None = None,
        admin_port: int = 9755,
    ) -> None:
        self.cache = cache
        self.topology_fetcher = topology_fetcher
        self.admin_port = admin_port
        self._html_cache: tuple[CachedRepresentations, bytes] | None = None
        super().__init__(address, _Handler)

    def render_html(self) -> bytes:
        snapshot, representations = self.cache.current()
        if self._html_cache is not None and self._html_cache[0] is representations:
            return self._html_cache[1]
        rendered = render_fleet_html(snapshot).encode("utf-8")
        self._html_cache = (representations, rendered)
        return rendered


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    _deadline: _Deadline

    def setup(self) -> None:
        self.connection = self.request
        self._deadline = _Deadline(self.connection)
        self.rfile = io.BufferedReader(_Reader(self._deadline))
        self.wfile = _Writer(self._deadline)

    def handle(self) -> None:
        try:
            super().handle()
        except OSError:
            # A timed-out or disconnected client must not kill the server.
            self.close_connection = True

    def log_message(self, message_format: str, *args: object) -> None:
        """The embedding shell owns logging; omit request metadata by default."""

    def _respond(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        allow: bool = False,
        csp: str | None = None,
    ) -> None:
        self.close_connection = True
        self.send_response_only(status)
        self.send_header("Date", self.date_time_string())
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        if csp is not None:
            self.send_header("Content-Security-Policy", csp)
        if allow:
            self.send_header("Allow", "GET, HEAD")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(
        self, code: int, message: str | None = None, explain: str | None = None
    ) -> None:
        # Never reflect arbitrary request text or emit the Python server banner.
        self._respond(code, b"HTTP request rejected\n", "text/plain; charset=utf-8")

    def handle_expect_100(self) -> bool:
        self.send_error(400)
        return False

    def _handle_usb_topology(self, server: _Server) -> None:
        parsed = urlsplit(self.path)
        if parsed.path != "/v1/usb/topology":
            self._respond(404, b"Not found\n", "text/plain; charset=utf-8")
            return
        params = parse_qs(parsed.query, keep_blank_values=True)
        if set(params) != {"node_id"} or len(params["node_id"]) != 1:
            self._respond(
                400,
                b"Missing or invalid node_id query parameter\n",
                "text/plain; charset=utf-8",
            )
            return
        node_id = params["node_id"][0]
        if NODE_ID_RE.fullmatch(node_id) is None:
            self._respond(404, b"Not found\n", "text/plain; charset=utf-8")
            return
        snapshot, _ = server.cache.current()
        device = next(
            (item for item in snapshot.devices if item.node_id == node_id), None
        )
        if device is None or device.kind != "usb":
            self._respond(404, b"Not found\n", "text/plain; charset=utf-8")
            return

        payload: Body | None = None
        fallback_reason = f"admin :{server.admin_port} unreachable"
        if server.topology_fetcher is not None:
            try:
                payload = server.topology_fetcher(device)
            except (OSError, ValueError, RuntimeError) as error:
                fallback_reason = f"topology fetch failed: {str(error)[:160]}"
                payload = None
        elif snapshot.authentication == "demo":
            payload = demo_usb_topology(device.node_id)
        elif device.admin_host:
            try:
                payload = fetch_usb_topology(
                    device.admin_host, port=server.admin_port, timeout=1.0
                )
            except (OSError, ValueError) as error:
                fallback_reason = (
                    f"admin :{server.admin_port} unreachable: {str(error)[:160]}"
                )
                payload = None
        else:
            fallback_reason = f"no admin_host observed for {device.node_id}"

        if (
            not isinstance(payload, dict)
            or type(payload.get("schema_version")) is not int
            or payload.get("schema_version") != 1
        ):
            payload = fallback_usb_topology(device, reason=fallback_reason)
        try:
            encoded = _encode_topology_json(payload)
            if len(encoded) > MAX_TOPOLOGY_BYTES:
                raise ValueError("topology response exceeds limit")
        except (TypeError, ValueError):
            encoded = _encode_topology_json(
                fallback_usb_topology(device, reason="topology response exceeded limit")
            )
        # Ensure response delivery still succeeds after a bounded upstream fetch.
        self._deadline.expires = max(self._deadline.expires, time.monotonic() + 0.5)
        self._respond(200, encoded, JSON_CONTENT_TYPE)

    def do_GET(self) -> None:
        if self.headers.get("Transfer-Encoding") is not None or self.headers.get_all(
            "Content-Length", []
        ) not in ([], ["0"]):
            self.send_error(400)
            return
        server = cast(_Server, self.server)
        if self.path == "/metrics":
            self._respond(
                200, server.cache.representations().metrics, prometheus.CONTENT_TYPE
            )
        elif self.path == "/v1/snapshot":
            self._respond(200, server.cache.representations().json, JSON_CONTENT_TYPE)
        elif self.path == "/":
            self._respond(200, server.render_html(), HTML_CONTENT_TYPE, csp=HTML_CSP)
        elif self.path == "/assets/fleet.js":
            self._respond(200, _FLEET_JS_BYTES, JS_CONTENT_TYPE)
        elif self.path.startswith("/v1/usb/topology"):
            self._handle_usb_topology(server)
        else:
            self._respond(404, b"Not found\n", "text/plain; charset=utf-8")

    def do_HEAD(self) -> None:
        self.do_GET()

    def _unsupported(self) -> None:
        self._respond(
            405, b"Method not allowed\n", "text/plain; charset=utf-8", allow=True
        )

    do_POST = _unsupported  # noqa: N815 - stdlib HTTP dispatch names
    do_PUT = _unsupported  # noqa: N815 - stdlib HTTP dispatch names
    do_PATCH = _unsupported  # noqa: N815 - stdlib HTTP dispatch names
    do_DELETE = _unsupported  # noqa: N815 - stdlib HTTP dispatch names
    do_OPTIONS = _unsupported  # noqa: N815 - stdlib HTTP dispatch names
    do_TRACE = _unsupported  # noqa: N815 - stdlib HTTP dispatch names
    do_CONNECT = _unsupported  # noqa: N815 - stdlib HTTP dispatch names


class MetricsServer:
    """Serve cached telemetry only after explicit :meth:`start`.

    ``listen`` must be an IPv4 literal. Non-loopback addresses require
    ``expose=True``. Port zero requests an OS-assigned port, available through
    :attr:`address` and :attr:`url` after starting. Closing waits for the single
    worker and its bounded active request, then releases the listener.
    """

    def __init__(
        self,
        cache: SnapshotCache,
        *,
        listen: str = "127.0.0.1",
        port: int = 9754,
        expose: bool = False,
        topology_fetcher: TopologyFetcher | None = None,
        admin_port: int = 9755,
    ) -> None:
        try:
            address = ipaddress.IPv4Address(listen)
        except ipaddress.AddressValueError as error:
            raise ValueError(
                "telemetry listen address must be an IPv4 literal"
            ) from error
        if not address.is_loopback and not expose:
            raise ValueError("non-loopback telemetry listen requires explicit exposure")
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("telemetry port must be between 0 and 65535")
        if type(admin_port) is not int or not 1 <= admin_port <= 65535:
            raise ValueError("telemetry admin port must be between 1 and 65535")
        self._cache = cache
        self._listen = str(address)
        self._port = port
        self._topology_fetcher = topology_fetcher
        self._admin_port = admin_port
        self._lock = threading.Lock()
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        """The bound address; unavailable before starting or after closing."""
        with self._lock:
            if self._server is None:
                raise RuntimeError("telemetry HTTP server is not running")
            address = self._server.server_address
            return str(address[0]), int(address[1])

    @property
    def url(self) -> str:
        host, port = self.address
        return f"http://{host}:{port}"

    def start(self) -> MetricsServer:
        with self._lock:
            if self._server is not None:
                return self
            server = _Server(
                (self._listen, self._port),
                self._cache,
                topology_fetcher=self._topology_fetcher,
                admin_port=self._admin_port,
            )
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                name="yoke-metrics-http",
                daemon=True,
            )
            try:
                thread.start()
            except BaseException:
                server.server_close()
                raise
            self._server = server
            self._thread = thread
        return self

    def close(self) -> None:
        with self._lock:
            if self._server is None:
                return
            self._server.shutdown()
            self._server.server_close()
            if self._thread is not None:
                self._thread.join()
            self._server = None
            self._thread = None

    def __enter__(self) -> MetricsServer:
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()
