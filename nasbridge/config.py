"""Deployment choices shared by the Pi web process and its optional worker."""

import ipaddress
import os

_MODES = {
    "standalone": (),
    "both": ("thunder", "motrix"),
    "thunder": ("thunder",),
    "motrix": ("motrix",),
}
_PRIVATE = tuple(
    ipaddress.ip_network(net)
    for net in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                "::1/128", "fc00::/7")
)


def enabled_engines():
    mode = os.getenv("PI_MODE", "").strip().lower() or "standalone"
    if mode not in _MODES:
        raise ValueError("PI_MODE 仅支持 standalone、both、thunder 或 motrix")
    return _MODES[mode]


def private_networks(value):
    """Restrict NAS_LAN to RFC 1918, loopback and IPv6 unique-local addresses."""
    if not value.strip():
        return _PRIVATE
    nets = tuple(ipaddress.ip_network(s.strip()) for s in value.split(","))
    for net in nets:
        if not any(net.version == p.version and net.subnet_of(p) for p in _PRIVATE):
            raise ValueError("NAS_LAN 只能包含私网或本机地址")
    return nets
