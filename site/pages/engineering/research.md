# Research archive

These studies preserve the evidence and assumptions behind Yoke’s
hardware direction. They are dated engineering research. Product
availability, prices, throughput estimates, and hardware claims have not
been revalidated by publishing this site.

| Study | Questions it addresses |
|---|---|
| [Feasibility](../../../doc/research/FEASIBILITY.md) | Bandwidth budgets, 4K120-over-10GbE paths, and open implementation questions |
| [Hardware survey](../../../doc/research/HARDWARE.md) | Commercial endpoints, bridge silicon, USB paths, and bench-unverified assumptions |
| [Compression](../../../doc/research/COMPRESSION.md) | Codec trade-offs, bandwidth, and proposed operating points |
| [Chipset and power review](../../../doc/research/CHIPSETS.md) | 2026-11-04: ZERO 3E USB controller, power path, PoE HAT, IR silicon and alternatives |
| [Cold review and dispositions](../../../doc/research/REVIEW-2026-11-04.md) | 2026-11-04: review findings and what was fixed, accepted or left open |
| [Seamless provisioning and no-PSK upgrades](../../../doc/research/SEAMLESS-PROVISIONING-AND-UPGRADES.md) | 2026-11-29: friction audit and architecture for signed no-PSK upgrades, browser onboarding, and zero-key LAN management |
| [USB 3.0 single-chip silicon and compression](../../../doc/research/USB3-SINGLE-CHIP-2026.md) | 2026-11-29: single-chip USB 3.0 passthrough silicon, compression over 1GbE/2.5GbE, and Linux SuperSpeed gadget path |

The selected [USB hardware design](../../../doc/design/USB-ENDPOINT.md)
uses ZERO 3E boards and USB 2 first. The earlier [endpoint study](../../../doc/design/EDGE-DEVICES.md)
connects those studies to proposed hardware. The
[software performance report](../../../doc/design/PERFORMANCE.md)
records reproducible software measurements separately.

For a concise view of implemented and planned work, use
[project status](../docs/project-status.md).
