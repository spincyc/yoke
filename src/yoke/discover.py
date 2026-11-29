"""Pure-stdlib mDNS / DNS-SD LAN discovery for Yoke appliances (ADR 0036).

Implements a bounded RFC 1035 / RFC 6762 DNS wire encoder and parser for
discovering ``_yoke._tcp.local`` services on ``224.0.0.251:5353`` without any
external dependencies (ADR 0008). Wire parsing is pure and sans-I/O so it can
be tested exhaustively offline without multicast routing.
"""

from __future__ import annotations

import contextlib
import ipaddress
import select
import socket
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

MDNS_GROUP = "224.0.0.251"
MDNS_PORT = 5353
YOKE_SERVICE_TYPE = "_yoke._tcp.local"

DNS_TYPE_A = 1
DNS_TYPE_PTR = 12
DNS_TYPE_TXT = 16
DNS_TYPE_AAAA = 28
DNS_TYPE_SRV = 33
DNS_CLASS_IN = 1
DNS_QU_BIT = 0x8000

_MAX_NAME_LEN = 255
_MAX_POINTER_JUMPS = 32
_MAX_PACKET_BYTES = 9000


class DiscoveryError(ValueError):
    """Raised on malformed DNS/mDNS packets or discovery socket errors."""


@dataclass(frozen=True)
class DnsRecord:
    """A parsed DNS resource record."""

    name: str
    rtype: int
    rclass: int
    ttl: int
    rdata: Any


@dataclass(frozen=True)
class DiscoveredAppliance:
    """A Yoke appliance discovered on the LAN via mDNS/DNS-SD."""

    instance: str
    hostname: str
    addresses: tuple[str, ...]
    port: int
    txt: dict[str, str]
    status: dict[str, Any] | None = None

    @property
    def primary_address(self) -> str:
        for addr in self.addresses:
            try:
                ipaddress.IPv4Address(addr)
                return addr
            except ValueError:
                continue
        if self.addresses:
            return self.addresses[0]
        return self.hostname

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "instance": self.instance,
            "hostname": self.hostname,
            "addresses": list(self.addresses),
            "address": self.primary_address,
            "port": self.port,
            "url": f"http://{self.primary_address}:{self.port}",
            "txt": dict(self.txt),
        }
        if self.status is not None:
            out["status"] = self.status
            out["yoke_version"] = self.status.get("yoke_version")
            out["firmware_version"] = self.status.get("firmware_version")
            out["role"] = self.status.get("role")
            out["setup_mode"] = self.status.get("setup_mode")
            endpoint = self.status.get("endpoint")
            if isinstance(endpoint, dict):
                out["node_id"] = endpoint.get("node_id")
                out["name"] = endpoint.get("name")
        return out


# -- Pure DNS wire encoder / decoder -----------------------------------------


def encode_dns_name(name: str) -> bytes:
    """Encode a dotted domain name in uncompressed DNS label format."""
    cleaned = name.strip().rstrip(".")
    if not cleaned:
        return b"\x00"
    parts = cleaned.split(".")
    buf = bytearray()
    for label in parts:
        encoded = label.encode("utf-8")
        if not 1 <= len(encoded) <= 63:
            raise DiscoveryError(f"invalid DNS label length in {name!r}")
        buf.append(len(encoded))
        buf.extend(encoded)
    buf.append(0)
    if len(buf) > _MAX_NAME_LEN:
        raise DiscoveryError(f"DNS name exceeds {_MAX_NAME_LEN} bytes: {name!r}")
    return bytes(buf)


def decode_dns_name(packet: bytes, offset: int) -> tuple[str, int]:
    """Decode a DNS name with strict bounds and compression-pointer loop guards."""
    labels: list[str] = []
    pos = offset
    next_offset: int | None = None
    visited: set[int] = set()
    jumps = 0
    total_len = 0

    while True:
        if pos >= len(packet):
            raise DiscoveryError("truncated DNS name")
        length = packet[pos]
        if length == 0:
            if next_offset is None:
                next_offset = pos + 1
            break
        if (length & 0xC0) == 0xC0:
            if pos + 1 >= len(packet):
                raise DiscoveryError("truncated DNS compression pointer")
            target = ((length & 0x3F) << 8) | packet[pos + 1]
            if target >= len(packet):
                raise DiscoveryError("out-of-bounds DNS compression pointer")
            if target in visited or jumps >= _MAX_POINTER_JUMPS:
                raise DiscoveryError("DNS compression pointer loop")
            visited.add(target)
            jumps += 1
            if next_offset is None:
                next_offset = pos + 2
            pos = target
            continue
        if (length & 0xC0) != 0:
            raise DiscoveryError("unsupported DNS label type bits")
        pos += 1
        if pos + length > len(packet):
            raise DiscoveryError("truncated DNS label")
        label = packet[pos : pos + length].decode("utf-8", errors="replace")
        labels.append(label)
        total_len += length + 1
        if total_len > _MAX_NAME_LEN:
            raise DiscoveryError("decoded DNS name exceeds 255 bytes")
        pos += length

    assert next_offset is not None
    return ".".join(labels), next_offset


def build_mdns_query(
    service_type: str = YOKE_SERVICE_TYPE, *, unicast_response: bool = True
) -> bytes:
    """Build an RFC 6762 mDNS PTR query packet for ``service_type``."""
    header = struct.pack("!HHHHHH", 0, 0, 1, 0, 0, 0)
    qname = encode_dns_name(service_type)
    qclass = DNS_CLASS_IN | (DNS_QU_BIT if unicast_response else 0)
    question = qname + struct.pack("!HH", DNS_TYPE_PTR, qclass)
    return header + question


def build_mdns_response(
    *,
    service_type: str = YOKE_SERVICE_TYPE,
    instance_name: str,
    hostname: str,
    port: int,
    ipv4: str | None = None,
    ipv6: str | None = None,
    txt: dict[str, str] | None = None,
    ttl: int = 120,
) -> bytes:
    """Build a valid mDNS response containing PTR, SRV, TXT, and A/AAAA records."""
    full_instance = (
        instance_name
        if instance_name.endswith(f".{service_type}")
        else f"{instance_name}.{service_type}"
    )
    host_fqdn = hostname if hostname.endswith(".local") else f"{hostname}.local"

    def _rr(name: str, rtype: int, rdata: bytes) -> bytes:
        return (
            encode_dns_name(name)
            + struct.pack("!HHIH", rtype, DNS_CLASS_IN, ttl, len(rdata))
            + rdata
        )

    records: list[bytes] = []
    # PTR: _yoke._tcp.local -> instance._yoke._tcp.local
    records.append(_rr(service_type, DNS_TYPE_PTR, encode_dns_name(full_instance)))
    # SRV: instance -> priority=0, weight=0, port, host_fqdn
    srv_rdata = struct.pack("!HHH", 0, 0, port) + encode_dns_name(host_fqdn)
    records.append(_rr(full_instance, DNS_TYPE_SRV, srv_rdata))
    # TXT
    txt_items = bytearray()
    for key, value in sorted((txt or {}).items()):
        entry = f"{key}={value}".encode()
        if len(entry) > 255:
            raise DiscoveryError("TXT entry exceeds 255 bytes")
        txt_items.append(len(entry))
        txt_items.extend(entry)
    if not txt_items:
        txt_items.append(0)
    records.append(_rr(full_instance, DNS_TYPE_TXT, bytes(txt_items)))
    if ipv4 is not None:
        records.append(_rr(host_fqdn, DNS_TYPE_A, ipaddress.IPv4Address(ipv4).packed))
    if ipv6 is not None:
        records.append(
            _rr(host_fqdn, DNS_TYPE_AAAA, ipaddress.IPv6Address(ipv6).packed)
        )

    header = struct.pack("!HHHHHH", 0, 0x8400, 0, len(records), 0, 0)
    return header + b"".join(records)


def _parse_txt(raw: bytes) -> dict[str, str]:
    out: dict[str, str] = {}
    pos = 0
    while pos < len(raw):
        length = raw[pos]
        pos += 1
        if pos + length > len(raw):
            raise DiscoveryError("truncated DNS TXT record")
        entry = raw[pos : pos + length].decode("utf-8", errors="replace")
        pos += length
        if not entry:
            continue
        if "=" in entry:
            key, val = entry.split("=", 1)
            if key:
                out[key] = val
        else:
            out[entry] = ""
    return out


def parse_dns_packet(packet: bytes) -> list[DnsRecord]:
    """Parse all answer, authority, and additional records from a DNS packet."""
    if len(packet) < 12 or len(packet) > _MAX_PACKET_BYTES:
        raise DiscoveryError(f"invalid DNS packet size: {len(packet)}")
    _txid, _flags, qdcount, ancount, nscount, arcount = struct.unpack(
        "!HHHHHH", packet[:12]
    )
    pos = 12
    for _ in range(qdcount):
        _, pos = decode_dns_name(packet, pos)
        if pos + 4 > len(packet):
            raise DiscoveryError("truncated DNS question")
        pos += 4

    records: list[DnsRecord] = []
    total_rrs = ancount + nscount + arcount
    if total_rrs > 256:
        raise DiscoveryError("excessive DNS resource record count")

    for _ in range(total_rrs):
        name, pos = decode_dns_name(packet, pos)
        if pos + 10 > len(packet):
            raise DiscoveryError("truncated DNS resource record header")
        rtype, rclass, ttl, rdlength = struct.unpack("!HHIH", packet[pos : pos + 10])
        pos += 10
        if pos + rdlength > len(packet):
            raise DiscoveryError("truncated DNS resource record rdata")
        rdata_start = pos
        rdata_raw = packet[pos : pos + rdlength]
        pos += rdlength

        parsed_rdata: Any = rdata_raw
        if rtype == DNS_TYPE_PTR:
            target, _ = decode_dns_name(packet, rdata_start)
            parsed_rdata = target
        elif rtype == DNS_TYPE_SRV:
            if rdlength < 7:
                raise DiscoveryError("truncated DNS SRV record")
            priority, weight, port = struct.unpack("!HHH", rdata_raw[:6])
            target, _ = decode_dns_name(packet, rdata_start + 6)
            parsed_rdata = (priority, weight, port, target)
        elif rtype == DNS_TYPE_TXT:
            parsed_rdata = _parse_txt(rdata_raw)
        elif rtype == DNS_TYPE_A:
            if rdlength != 4:
                raise DiscoveryError("invalid DNS A record length")
            parsed_rdata = str(ipaddress.IPv4Address(rdata_raw))
        elif rtype == DNS_TYPE_AAAA:
            if rdlength != 16:
                raise DiscoveryError("invalid DNS AAAA record length")
            parsed_rdata = str(ipaddress.IPv6Address(rdata_raw))

        records.append(
            DnsRecord(
                name=name,
                rtype=rtype,
                rclass=rclass & 0x7FFF,
                ttl=ttl,
                rdata=parsed_rdata,
            )
        )
    return records


class MdnsCollector:
    """Aggregate mDNS PTR/SRV/TXT/A/AAAA records into discovered Yoke appliances."""

    def __init__(self, service_type: str = YOKE_SERVICE_TYPE) -> None:
        self._service_type = service_type.lower().rstrip(".")
        self._instances: set[str] = set()
        self._srv: dict[str, tuple[str, int]] = {}
        self._txt: dict[str, dict[str, str]] = {}
        self._addrs: dict[str, list[str]] = {}

    def feed_packet(self, packet: bytes, *, source_ip: str | None = None) -> None:
        """Ingest one raw UDP mDNS datagram; silently ignore malformed packets."""
        try:
            records = parse_dns_packet(packet)
        except DiscoveryError:
            return
        self.feed_records(records, source_ip=source_ip)

    def feed_records(
        self, records: list[DnsRecord], *, source_ip: str | None = None
    ) -> None:
        for rr in records:
            lname = rr.name.lower().rstrip(".")
            if rr.rtype == DNS_TYPE_PTR and lname == self._service_type:
                if isinstance(rr.rdata, str) and rr.rdata:
                    self._instances.add(rr.rdata.rstrip("."))
            elif rr.rtype == DNS_TYPE_SRV and isinstance(rr.rdata, tuple):
                _, _, port, target = rr.rdata
                if lname.endswith(f".{self._service_type}"):
                    self._instances.add(rr.name.rstrip("."))
                self._srv[lname] = (str(target).rstrip("."), int(port))
                if source_ip:
                    host_key = str(target).lower().rstrip(".")
                    bucket = self._addrs.setdefault(host_key, [])
                    if source_ip not in bucket:
                        bucket.append(source_ip)
            elif rr.rtype == DNS_TYPE_TXT and isinstance(rr.rdata, dict):
                self._txt[lname] = dict(rr.rdata)
            elif rr.rtype in (DNS_TYPE_A, DNS_TYPE_AAAA) and isinstance(rr.rdata, str):
                bucket = self._addrs.setdefault(lname, [])
                if rr.rdata not in bucket:
                    bucket.append(rr.rdata)

    def devices(self) -> list[DiscoveredAppliance]:
        """Return sorted discovered Yoke appliances."""
        found: list[DiscoveredAppliance] = []
        for instance in sorted(self._instances):
            key = instance.lower().rstrip(".")
            srv = self._srv.get(key)
            if srv is None:
                continue
            hostname, port = srv
            host_key = hostname.lower().rstrip(".")
            # Prefer explicit A/AAAA records, deduplicated preserving order.
            addrs = tuple(self._addrs.get(host_key, ()))
            txt = dict(self._txt.get(key, {}))
            found.append(
                DiscoveredAppliance(
                    instance=instance,
                    hostname=hostname,
                    addresses=addrs,
                    port=port,
                    txt=txt,
                )
            )
        found.sort(
            key=lambda dev: (dev.hostname.lower(), dev.primary_address, dev.port)
        )
        return found


def discover_mdns(
    *,
    timeout: float = 2.0,
    service_type: str = YOKE_SERVICE_TYPE,
    interface: str = "0.0.0.0",
    probe_status: bool = False,
    status_fn: Callable[[str, int], dict[str, Any]] | None = None,
) -> list[DiscoveredAppliance]:
    """Query the LAN via mDNS multicast (``224.0.0.251:5353``) for Yoke boxes.

    Uses an ephemeral UDP socket with the RFC 6762 QU (unicast-response) bit
    set so unprivileged workstations can discover devices even when port 5353
    is owned by ``systemd-resolved`` or ``avahi-daemon``, while also subscribing
    to the multicast group when the host OS permits it.
    """
    if timeout <= 0 or timeout > 30.0:
        raise DiscoveryError("discovery timeout must be between 0 and 30 seconds")

    collector = MdnsCollector(service_type=service_type)
    query_qu = build_mdns_query(service_type, unicast_response=True)
    query_qm = build_mdns_query(service_type, unicast_response=False)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        if interface and interface != "0.0.0.0":
            sock.setsockopt(
                socket.IPPROTO_IP,
                socket.IP_MULTICAST_IF,
                socket.inet_aton(interface),
            )
        # Try binding 5353 + joining multicast to hear standard multicast replies;
        # fall back to an ephemeral port with QU unicast-response replies.
        bound_mcast = False
        try:
            sock.bind(("", MDNS_PORT))
            mreq = socket.inet_aton(MDNS_GROUP) + socket.inet_aton(
                interface or "0.0.0.0"
            )
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            bound_mcast = True
        except OSError:
            sock.close()
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            if interface and interface != "0.0.0.0":
                sock.setsockopt(
                    socket.IPPROTO_IP,
                    socket.IP_MULTICAST_IF,
                    socket.inet_aton(interface),
                )
            sock.bind((interface or "0.0.0.0", 0))

        sock.setblocking(False)
        try:
            sock.sendto(query_qu, (MDNS_GROUP, MDNS_PORT))
            if bound_mcast:
                sock.sendto(query_qm, (MDNS_GROUP, MDNS_PORT))
        except OSError:
            return []

        deadline = time.monotonic() + timeout
        retried = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not retried and remaining < timeout / 2:
                retried = True
                with contextlib.suppress(OSError):
                    sock.sendto(query_qu, (MDNS_GROUP, MDNS_PORT))
            ready, _, _ = select.select([sock], [], [], min(remaining, 0.2))
            if not ready:
                continue
            try:
                data, addr = sock.recvfrom(_MAX_PACKET_BYTES)
            except OSError:
                continue
            collector.feed_packet(data, source_ip=str(addr[0]))
    finally:
        sock.close()

    devices = collector.devices()
    if probe_status and devices:
        fetcher = status_fn
        if fetcher is None:
            from yoke import admin as admin_mod

            def _default_fetch(host: str, port: int) -> dict[str, Any]:
                return admin_mod.http_status(host, port=port, timeout=3.0)

            fetcher = _default_fetch
        enriched: list[DiscoveredAppliance] = []
        for dev in devices:
            st: dict[str, Any] | None = None
            try:
                st = fetcher(dev.primary_address, dev.port)
            except Exception:
                st = None
            enriched.append(
                DiscoveredAppliance(
                    instance=dev.instance,
                    hostname=dev.hostname,
                    addresses=dev.addresses,
                    port=dev.port,
                    txt=dev.txt,
                    status=st,
                )
            )
        return enriched
    return devices


def format_discovered_table(devices: list[DiscoveredAppliance]) -> str:
    """Format discovered Yoke appliances as a compact operator table."""
    if not devices:
        return "(no Yoke appliances discovered via mDNS)"
    headers = ("HOSTNAME", "ADDRESS", "PORT", "ROLE", "VERSION", "FIRMWARE", "SETUP")
    rows: list[tuple[str, ...]] = [headers]
    for dev in devices:
        st = dev.status or {}
        role = str(st.get("role") or dev.txt.get("role") or "-")
        ver = str(st.get("yoke_version") or dev.txt.get("version") or "-")
        fw = str(st.get("firmware_version") or dev.txt.get("firmware") or "-")
        setup = (
            "setup-needed"
            if st.get("setup_mode") is True
            else ("ready" if st.get("setup_mode") is False else "-")
        )
        rows.append(
            (
                dev.hostname,
                dev.primary_address,
                str(dev.port),
                role,
                ver,
                fw,
                setup,
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(headers))]
    return "\n".join(
        "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip()
        for row in rows
    )
