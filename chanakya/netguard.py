"""Keeps Chanakya in-house: the model server and databases must be on this server or your
private network. A public internet address is refused while the offline lock is on.

Extra internal ranges (for networks that use non-private addresses) can be listed in
CHANAKYA_ALLOW_NETWORKS, e.g. "100.64.0.0/10, 164.100.0.0/16", in /etc/chanakya/chanakya.env.
The installer also gives the same list to systemd, which blocks all other traffic at kernel level.
"""

from __future__ import annotations

import ipaddress
import os
import socket
from urllib.parse import urlparse


def _extra_networks():
    nets = []
    for part in os.environ.get("CHANAKYA_ALLOW_NETWORKS", "").replace(";", ",").replace(" ", ",").split(","):
        if part.strip():
            try:
                nets.append(ipaddress.ip_network(part.strip(), strict=False))
            except ValueError:
                pass
    return nets


def _internal_ip(ip: ipaddress._BaseAddress) -> bool:
    if ip.is_loopback or ip.is_private or ip.is_link_local:
        return not ip.is_unspecified
    return any(ip in n for n in _extra_networks())


def check_host(host: str) -> tuple[bool, str]:
    """(True, '') if every address the host name points to is internal."""
    host = (host or "").strip().strip("[]")
    if not host:
        return True, ""
    try:
        return (True, "") if _internal_ip(ipaddress.ip_address(host)) else \
            (False, f"{host} is a public internet address")
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False, f"{host} cannot be found on this network"
    addrs = {i[4][0].split("%")[0] for i in infos}
    public = [a for a in addrs if not _internal_ip(ipaddress.ip_address(a))]
    if public:
        return False, f"{host} points to a public internet address ({public[0]})"
    return True, ""


def check_url(url: str) -> tuple[bool, str]:
    return check_host(urlparse(url).hostname or "")


def explain(what: str, why: str) -> str:
    return (f"Offline lock: the {what} must be on this server or your own network, but {why}. "
            "Nothing is sent outside. An admin can change this under Safety, or add your internal "
            "range to CHANAKYA_ALLOW_NETWORKS.")
