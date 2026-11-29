"""Offline unit tests for pure-stdlib mDNS/DNS-SD discovery (ADR 0036)."""

from __future__ import annotations

import struct

import pytest

from yoke import discover


def test_mdns_query_and_response_roundtrip() -> None:
    query = discover.build_mdns_query()
    # Header has QDCOUNT=1, ANCOUNT=0
    assert struct.unpack("!HHHHHH", query[:12]) == (0, 0, 1, 0, 0, 0)
    assert discover.parse_dns_packet(query) == []

    pkt1 = discover.build_mdns_response(
        instance_name="yoke-a3f1",
        hostname="yoke-a3f1.local",
        port=9755,
        ipv4="10.0.7.31",
        txt={"version": "0.1.0", "role": "computer"},
    )
    pkt2 = discover.build_mdns_response(
        instance_name="yoke-b904",
        hostname="yoke-b904.local",
        port=9755,
        ipv4="10.0.7.32",
        ipv6="fe80::1",
        txt={"version": "0.1.0", "role": "device"},
    )
    collector = discover.MdnsCollector()
    collector.feed_packet(pkt1)
    collector.feed_packet(pkt2)

    devices = collector.devices()
    assert len(devices) == 2
    assert devices[0].hostname == "yoke-a3f1.local"
    assert devices[0].primary_address == "10.0.7.31"
    assert devices[0].port == 9755
    assert devices[0].txt == {"role": "computer", "version": "0.1.0"}
    assert devices[1].hostname == "yoke-b904.local"
    assert devices[1].addresses == ("10.0.7.32", "fe80::1")

    table = discover.format_discovered_table(devices)
    assert "yoke-a3f1.local" in table
    assert "10.0.7.31" in table
    assert "computer" in table


def test_dns_name_compression_pointer_and_loop_guard() -> None:
    # Build a packet with a valid compression pointer and verify decoding
    base = bytearray(12)
    base.extend(discover.encode_dns_name("_yoke._tcp.local"))  # starts at 12
    ptr_offset = len(base)
    # "box" + pointer to offset 12
    base.extend(b"\x03box" + struct.pack("!H", 0xC000 | 12))
    decoded, after = discover.decode_dns_name(bytes(base), ptr_offset)
    assert decoded == "box._yoke._tcp.local"
    assert after == ptr_offset + 6

    # Self-referential pointer loop MUST raise DiscoveryError, never hang
    loop_pkt = bytearray(12)
    loop_pkt.extend(struct.pack("!H", 0xC000 | 12))
    with pytest.raises(discover.DiscoveryError, match="loop"):
        discover.decode_dns_name(bytes(loop_pkt), 12)

    # Truncated packets raise cleanly and are ignored by collector
    collector = discover.MdnsCollector()
    collector.feed_packet(b"\x00\x01\x02")
    assert collector.devices() == []
