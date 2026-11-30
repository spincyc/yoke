"""Real loopback HTTP coverage; no device or control-network access."""

from __future__ import annotations

import json
import socket
import threading
import time
from dataclasses import replace
from http.client import HTTPConnection

import pytest

from yoke.core.types import MAX_TRACKED, Body, UsbResourceSummary
from yoke.telemetry import http, prometheus
from yoke.telemetry.demo import demo_snapshot, demo_usb_topology
from yoke.telemetry.http import MetricsServer, SnapshotCache
from yoke.telemetry.model import (
    EVENTS,
    MAX_COUNTER,
    MAX_SNAPSHOT_BYTES,
    DeviceSnapshot,
    Snapshot,
)
from yoke.telemetry.web_ui import FLEET_JS, HTML_CSP


def sample(uptime: float = 1.0) -> Snapshot:
    return Snapshot(uptime, "open-unauthenticated", (), {"ok": 3})


def request(
    server: MetricsServer,
    path: str = "/v1/snapshot",
    method: str = "GET",
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    connection = HTTPConnection(*server.address, timeout=2.0)
    try:
        connection.request(method, path, body=body)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def test_cache_detaches_models_and_publishes_immutable_representations() -> None:
    original = sample()
    cache = SnapshotCache(original)
    first = cache.representations()
    original.observer["ok"] = 99
    detached = cache.snapshot()
    detached.observer["ok"] = 100
    assert cache.snapshot().observer["ok"] == 3
    assert cache.representations() is first
    cache.update(replace(original, uptime_seconds=2.0))
    assert cache.snapshot().uptime_seconds == 2.0
    assert json.loads(first.json)["uptime_seconds"] == 1.0
    assert cache.representations() is not first


def test_failed_update_keeps_previous_coherent_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = SnapshotCache(sample())
    previous = cache.representations()
    monkeypatch.setattr(prometheus, "render", lambda _: b"x" * 33)
    monkeypatch.setattr(http, "MAX_METRICS_BYTES", 32)
    with pytest.raises(ValueError, match="response size"):
        cache.update(sample(2))
    assert cache.representations() is previous
    assert cache.snapshot().uptime_seconds == 1


def test_scrapes_reuse_bytes_without_sampling_or_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = SnapshotCache(sample())
    cached = cache.representations()

    def forbidden(*args: object, **kwargs: object) -> bytes:
        pytest.fail("a scrape must not sample, clone, or render")

    monkeypatch.setattr(Snapshot, "to_json", forbidden)
    monkeypatch.setattr(Snapshot, "to_body", forbidden)
    monkeypatch.setattr(prometheus, "render", forbidden)
    with MetricsServer(cache, port=0) as server:
        assert server.start() is server
        for path, body, content_type in (
            ("/v1/snapshot", cached.json, http.JSON_CONTENT_TYPE),
            ("/metrics", cached.metrics, prometheus.CONTENT_TYPE),
        ):
            for _ in range(2):
                status, headers, response = request(server, path)
                assert status == 200
                assert response == body
                assert headers["Content-Length"] == str(len(body))
                assert headers["Content-Type"] == content_type
                assert headers["Connection"] == "close"
                assert headers["Cache-Control"] == "no-store"
                assert "Server" not in headers
            status, headers, response = request(server, path, "HEAD")
            assert status == 200
            assert response == b""
            assert headers["Content-Length"] == str(len(body))


@pytest.mark.parametrize(
    "path",
    [
        "/missing",
        "/metrics?x=1",
        "/v2/snapshot",
        "/assets/missing.js",
        "/v1/usb/topology/extra",
    ],
)
def test_unknown_routes(path: str) -> None:
    with MetricsServer(SnapshotCache(sample()), port=0) as server:
        assert request(server, path)[0] == 404
        status, headers, body = request(server, path, "HEAD")
        assert status == 404
        assert body == b""
        assert int(headers["Content-Length"]) > 0


@pytest.mark.parametrize(
    "method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"]
)
def test_uploads_and_commands_are_not_supported(method: str) -> None:
    with MetricsServer(SnapshotCache(sample()), port=0) as server:
        status, headers, _ = request(server, "/v1/snapshot", method, b"command")
        assert status == 405
        assert headers["Allow"] == "GET, HEAD"
        assert request(server, "/metrics", "UNKNOWN")[0] == 501


def test_get_with_body_and_expect_continue_are_rejected() -> None:
    with MetricsServer(SnapshotCache(sample()), port=0) as server:
        assert request(server, body=b"unwanted")[0] == 400
        with socket.create_connection(server.address, timeout=2) as connection:
            connection.sendall(
                b"POST /v1/snapshot HTTP/1.1\r\nHost: test\r\n"
                b"Expect: 100-continue\r\nContent-Length: 100\r\n\r\n"
            )
            assert connection.recv(1024).startswith(b"HTTP/1.1 400")


@pytest.mark.parametrize("listen", ["localhost", "::1", "invalid", "127.1"])
def test_only_literal_ipv4_listen_addresses(listen: str) -> None:
    with pytest.raises(ValueError, match="IPv4 literal"):
        MetricsServer(SnapshotCache(sample()), listen=listen)


@pytest.mark.parametrize("listen", ["0.0.0.0", "192.0.2.10"])
def test_nonloopback_requires_explicit_exposure_without_binding(listen: str) -> None:
    with pytest.raises(ValueError, match="explicit exposure"):
        MetricsServer(SnapshotCache(sample()), listen=listen)
    MetricsServer(SnapshotCache(sample()), listen=listen, expose=True)


@pytest.mark.parametrize("port", [-1, 65536, True])
def test_invalid_ports(port: int) -> None:
    with pytest.raises(ValueError, match="port"):
        MetricsServer(SnapshotCache(sample()), port=port)


def test_explicit_lifecycle_releases_listener() -> None:
    server = MetricsServer(SnapshotCache(sample()), port=0)
    with pytest.raises(RuntimeError, match="not running"):
        _ = server.address
    server.close()
    server.start()
    address = server.address
    assert server.url == f"http://127.0.0.1:{address[1]}"
    assert request(server)[0] == 200
    server.close()
    server.close()
    with pytest.raises(OSError), socket.create_connection(address, timeout=0.1):
        pass
    with pytest.raises(RuntimeError, match="not running"):
        _ = server.url


def test_slow_headers_have_an_absolute_deadline_and_close_drains_one_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(http, "REQUEST_DEADLINE_SECONDS", 0.15)
    server = MetricsServer(SnapshotCache(sample()), port=0).start()
    connections: list[socket.socket] = []
    started = time.monotonic()
    try:
        first = socket.create_connection(server.address, timeout=2)
        connections.append(first)
        first.sendall(b"G")
        for _ in range(4):
            time.sleep(0.05)
            try:
                first.sendall(b"E")
            except OSError:
                break
        assert first.recv(1024) == b""
        assert request(server)[0] == 200
        for _ in range(3):
            connection = socket.create_connection(server.address, timeout=2)
            connections.append(connection)
            connection.sendall(b"GET /metrics HTTP/1.1\r\n")
        workers = [
            thread
            for thread in threading.enumerate()
            if thread.name == "yoke-metrics-http"
        ]
        assert len(workers) == 1
        server.close()
        assert not workers[0].is_alive()
        assert time.monotonic() - started < 1.5
    finally:
        server.close()
        for connection in connections:
            connection.close()


def test_cache_updates_are_atomic_during_reads() -> None:
    cache = SnapshotCache(sample())
    seen: list[bytes] = []

    def read_samples() -> None:
        for _ in range(100):
            seen.append(cache.representations().json)

    worker = threading.Thread(target=read_samples)
    worker.start()
    for uptime in range(1, 10):
        cache.update(sample(float(uptime)))
    worker.join()
    assert seen
    assert all(1 <= json.loads(value)["uptime_seconds"] <= 9 for value in seen)


def test_maximum_fleet_has_a_separate_bounded_metrics_budget() -> None:
    devices = tuple(
        DeviceSnapshot(
            node_id=f"hdmi-{index:027d}",
            name="",
            kind="hdmi",
            role="consumer",
            state="active",
            live=True,
            last_seen_age_seconds=1,
            pairing_producer="p",
            driver_detail=None,
            control_frames=MAX_COUNTER,
            control_bytes=MAX_COUNTER,
            events=dict.fromkeys(EVENTS, MAX_COUNTER),
        )
        for index in range(MAX_TRACKED)
    )
    snapshot = Snapshot(1, "open-unauthenticated", devices, {})
    representations = SnapshotCache(snapshot).representations()
    assert len(representations.json) < MAX_SNAPSHOT_BYTES
    assert MAX_SNAPSHOT_BYTES < len(representations.metrics) <= http.MAX_METRICS_BYTES


def test_fleet_web_ui_html_csp_escaping_and_js_bundle() -> None:
    snap = demo_snapshot(12.0)
    poisoned = replace(
        snap.devices[0],
        name='Bad <script>alert("xss")</script> name',
        driver_detail="<img src=x onerror=alert(1)>",
    )
    snap = replace(snap, devices=(poisoned, *snap.devices[1:]))
    with MetricsServer(SnapshotCache(snap), port=0) as server:
        status, headers, body = request(server, "/")
        assert status == 200
        assert headers["Content-Type"] == "text/html; charset=utf-8"
        assert headers["Content-Security-Policy"] == HTML_CSP
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Cache-Control"] == "no-store"
        text = body.decode("utf-8")
        assert '<script src="/assets/fleet.js" defer></script>' in text
        # Strictly one external script tag; zero inline <script>.
        assert text.count("<script") == 1
        assert "<script>alert" not in text
        assert "&lt;script&gt;alert" in text
        assert "<img src=x" not in text
        assert "usb-desk" in text
        assert "3/8 dev" in text
        assert "!1 omitted" in text
        assert "ep_in_full" in text
        assert "USB Saturation / Error Alert" in text
        assert '<option value="usb">usb</option>' in text
        assert 'id="btn-pause"' in text

        head_status, head_headers, head_body = request(server, "/", "HEAD")
        assert head_status == 200
        assert head_body == b""
        assert head_headers["Content-Length"] == str(len(body))
        assert head_headers["Content-Security-Policy"] == HTML_CSP

        js_status, js_headers, js_body = request(server, "/assets/fleet.js")
        assert js_status == 200
        assert js_headers["Content-Type"] == "application/javascript; charset=utf-8"
        assert js_body == FLEET_JS.encode("utf-8")
        assert "innerHTML" not in FLEET_JS
        assert "outerHTML" not in FLEET_JS
        assert "insertAdjacentHTML" not in FLEET_JS
        assert "/v1/snapshot" in FLEET_JS
        assert "/v1/usb/topology?node_id=" in FLEET_JS

        js_head_status, js_head_headers, js_head_body = request(
            server, "/assets/fleet.js", "HEAD"
        )
        assert js_head_status == 200
        assert js_head_body == b""
        assert js_head_headers["Content-Length"] == str(len(js_body))

        for path in ("/", "/assets/fleet.js", "/v1/usb/topology?node_id=usb-desk"):
            st, hdrs, _ = request(server, path, "POST", b"x")
            assert st == 405
            assert hdrs["Allow"] == "GET, HEAD"


def test_usb_topology_route_demo_mock_fallback_and_ssrf_guard() -> None:
    snap = demo_snapshot(5.0)
    with MetricsServer(SnapshotCache(snap), port=0) as server:
        status, headers, body = request(server, "/v1/usb/topology?node_id=usb-desk")
        assert status == 200
        assert headers["Content-Type"] == http.JSON_CONTENT_TYPE
        doc = json.loads(body)
        assert doc == demo_usb_topology("usb-desk")

        h_status, h_headers, h_body = request(
            server, "/v1/usb/topology?node_id=usb-desk", "HEAD"
        )
        assert h_status == 200
        assert h_body == b""
        assert h_headers["Content-Length"] == str(len(body))

        # Non-USB or unknown nodes -> 404.
        assert request(server, "/v1/usb/topology?node_id=camera-east")[0] == 404
        assert request(server, "/v1/usb/topology?node_id=unknown-usb")[0] == 404
        # Missing or extra query parameters -> 400.
        assert request(server, "/v1/usb/topology")[0] == 400
        assert request(server, "/v1/usb/topology?node_id=usb-desk&other=1")[0] == 400

    # SSRF guard: fetcher is NEVER called for non-observed / non-USB / malformed ids.
    seen_devices: list[str] = []

    def custom_fetcher(device: DeviceSnapshot) -> Body | None:
        seen_devices.append(device.node_id)
        return {
            "schema_version": 1,
            "role": "device",
            "node_id": device.node_id,
            "summary": {"devices": 2, "devices_max": 8},
            "roots": [],
            "errors": [],
        }

    with MetricsServer(
        SnapshotCache(snap), port=0, topology_fetcher=custom_fetcher
    ) as server:
        for ssrf_path in (
            "/v1/usb/topology?node_id=127.0.0.1",
            "/v1/usb/topology?node_id=http://169.254.169.254/",
            "/v1/usb/topology?node_id=../v1/status",
            "/v1/usb/topology?node_id=camera-east",
            "/v1/usb/topology?node_id=missing-node",
        ):
            assert request(server, ssrf_path)[0] == 404
        assert seen_devices == []

        status, _, body = request(server, "/v1/usb/topology?node_id=usb-desk")
        assert status == 200
        assert seen_devices == ["usb-desk"]
        assert json.loads(body)["summary"]["devices"] == 2

    # Graceful YWP/1 fallback when fetcher raises or returns None or no admin_host.
    def failing_fetcher(_device: DeviceSnapshot) -> Body | None:
        raise OSError("connection refused")

    usb_dev = DeviceSnapshot(
        node_id="usb-lab",
        name="Lab USB",
        kind="usb",
        role="producer",
        state="active",
        live=True,
        last_seen_age_seconds=0.4,
        pairing_producer=None,
        driver_detail="1 omitted (ep_in_full)",
        control_frames=12,
        control_bytes=2400,
        events={},
        usb=UsbResourceSummary(
            devices=3,
            devices_max=8,
            omitted=1,
            ep_in=7,
            ep_in_max=7,
            ep_out=2,
            ep_out_max=7,
            ifaces=9,
            ifaces_max=32,
            err_code="ep_in_full",
        ),
        admin_host=None,
    )
    live_snap = Snapshot(5.0, "site-psk", (usb_dev,), {"ok": 12})
    for fetcher in (failing_fetcher, lambda _d: None, None):
        with MetricsServer(
            SnapshotCache(live_snap), port=0, topology_fetcher=fetcher
        ) as server:
            status, _, body = request(server, "/v1/usb/topology?node_id=usb-lab")
            assert status == 200
            doc = json.loads(body)
            assert doc["schema_version"] == 1
            assert doc["source"] == "ywp-fallback"
            assert doc["roots"] == []
            assert doc["summary"]["devices"] == 3
            assert doc["summary"]["omitted"] == 1
            assert doc["summary"]["err_code"] == "ep_in_full"
            assert doc["errors"]


@pytest.mark.parametrize("admin_port", [0, -1, 65536, True])
def test_invalid_admin_ports(admin_port: int) -> None:
    with pytest.raises(ValueError, match="admin port"):
        MetricsServer(SnapshotCache(sample()), admin_port=admin_port)
