"""The PC side of the point-to-point link to the switch's MGMT port.

* Lists wired Ethernet interfaces (USB adapters and built-in NICs) and flags the one
  carrying the internet connection.
* Picks a private /24 that doesn't overlap anything the PC already uses.
* Configures the address with NetworkManager (a dedicated, high-priority profile, so
  another profile that also matches the interface can't grab it when the link comes up),
  or with `ip addr` if NetworkManager doesn't manage the interface.
* Opens the firewall for TFTP/DHCP on that interface only (firewalld 'trusted' zone).
"""
from __future__ import annotations

import ipaddress
import json
import os
import time
from dataclasses import dataclass

from .system import run, which

PROFILE = "c6800-convert"
DEFAULT_SUBNETS = ["10.10.10.0/24", "10.254.254.0/24", "172.31.254.0/24", "192.168.254.0/24"]


@dataclass
class Nic:
    name: str
    mac: str
    driver: str
    usb: bool
    carrier: bool | None
    addrs: list[str]
    default_route: bool
    nm_state: str          # "", "unmanaged", "connected (<profile>)", ...

    def describe(self) -> str:
        kind = "USB adapter" if self.usb else "built-in"
        link = {True: "cable connected", False: "no cable/link", None: "link unknown"}[self.carrier]
        bits = [f"{self.name:<16} {kind:<11} {self.driver or '?':<10} {self.mac}", link]
        if self.addrs:
            bits.append("addr " + ", ".join(self.addrs))
        if self.default_route:
            bits.append("CARRIES YOUR INTERNET CONNECTION")
        return " | ".join(bits)


def _read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _ip_json(*args: str) -> list:
    p = run(["ip", "-j", *args], check=False)
    try:
        return json.loads(p.stdout or "[]")
    except json.JSONDecodeError:
        return []


def nm_available() -> bool:
    return bool(which("nmcli")) and run(["nmcli", "-t", "-f", "RUNNING", "general"],
                                        check=False).stdout.strip() == "running"


def nm_device_state(name: str) -> str:
    if not nm_available():
        return ""
    p = run(["nmcli", "-t", "-f", "GENERAL.STATE,GENERAL.CONNECTION", "device", "show", name], check=False)
    vals = dict(l.split(":", 1) for l in p.stdout.splitlines() if ":" in l)
    state = vals.get("GENERAL.STATE", "")
    conn = vals.get("GENERAL.CONNECTION", "")
    if "unmanaged" in state:
        return "unmanaged"
    return f"{state.split('(')[-1].rstrip(')')}" + (f" ({conn})" if conn and conn != "--" else "")


def list_nics() -> list[Nic]:
    defaults = {r.get("dev") for r in _ip_json("route", "show", "default")}
    addr_info = {a["ifname"]: a for a in _ip_json("-4", "addr", "show")}
    nics = []
    for name in sorted(os.listdir("/sys/class/net")):
        p = f"/sys/class/net/{name}"
        if name == "lo" or not os.path.exists(f"{p}/device"):
            continue                       # loopback / virtual (bridge, veth, tun, docker...)
        if os.path.exists(f"{p}/wireless") or os.path.exists(f"{p}/phy80211"):
            continue
        if _read(f"{p}/type") != "1":
            continue                       # not Ethernet
        devpath = os.path.realpath(f"{p}/device")
        driver = os.path.basename(os.path.realpath(f"{p}/device/driver")) if os.path.exists(f"{p}/device/driver") else ""
        carrier = _read(f"{p}/carrier")
        addrs = [f"{a['local']}/{a['prefixlen']}" for a in addr_info.get(name, {}).get("addr_info", [])]
        nics.append(Nic(name=name, mac=_read(f"{p}/address") or "?", driver=driver, usb="/usb" in devpath,
                        carrier=None if carrier is None else carrier == "1", addrs=addrs,
                        default_route=name in defaults, nm_state=nm_device_state(name)))
    return nics


def used_networks(exclude_iface: str) -> list[ipaddress.IPv4Network]:
    nets = []
    for r in _ip_json("-4", "route", "show", "table", "all"):
        if r.get("dev") == exclude_iface or r.get("dst") in (None, "default"):
            continue
        try:
            nets.append(ipaddress.ip_network(r["dst"], strict=False))
        except ValueError:
            pass
    for a in _ip_json("-4", "addr", "show"):
        if a.get("ifname") == exclude_iface:
            continue
        for ai in a.get("addr_info", []):
            nets.append(ipaddress.ip_network(f"{ai['local']}/{ai['prefixlen']}", strict=False))
    return [n for n in nets if n.version == 4 and n.prefixlen > 0]


def pick_subnet(requested: str | None, iface: str) -> tuple[ipaddress.IPv4Network, list[str]]:
    """Return (subnet, notes). A requested subnet is used even if it overlaps (with a note)."""
    used = used_networks(iface)
    notes = []
    if requested:
        net = ipaddress.ip_network(requested, strict=False)
        clash = [str(u) for u in used if u.overlaps(net)]
        if clash:
            notes.append(f"{net} overlaps networks this PC already uses ({', '.join(clash)}); "
                         f"the switch may be unreachable or your LAN may be disturbed.")
        return net, notes
    for cand in DEFAULT_SUBNETS:
        net = ipaddress.ip_network(cand)
        clash = [str(u) for u in used if u.overlaps(net)]
        if not clash:
            return net, notes
        notes.append(f"skipping {cand}: overlaps {', '.join(clash)}")
    raise RuntimeError("all default subnets overlap existing networks; pass --subnet")


class HostNetwork:
    def __init__(self, ui, iface: str, subnet: ipaddress.IPv4Network):
        self.ui = ui
        self.iface = iface
        self.net = subnet
        hosts = list(subnet.hosts())
        self.pc_ip = str(hosts[0])           # .1
        self.sw_ip = str(hosts[1])           # .2
        self.netmask = str(subnet.netmask)
        self.prefix = subnet.prefixlen
        self.dhcp_range = (str(hosts[99]), str(hosts[149])) if len(hosts) > 150 else None
        self.use_nm = nm_available() and nm_device_state(iface) not in ("", "unmanaged")
        self._fw_added = False
        self._ip_added = False

    @property
    def mac(self) -> str:
        return _read(f"/sys/class/net/{self.iface}/address") or ""

    # ------------------------------------------------------------------ setup
    def setup(self) -> None:
        fw = firewalld_running()
        if self.use_nm:
            exists = run(["nmcli", "-t", "-f", "NAME", "connection", "show"], check=False).stdout.splitlines()
            settings = ["connection.interface-name", self.iface,
                        "ipv4.method", "manual", "ipv4.addresses", f"{self.pc_ip}/{self.prefix}",
                        "ipv4.gateway", "", "ipv4.never-default", "yes", "ipv4.ignore-auto-dns", "yes",
                        "ipv6.method", "disabled",
                        "connection.autoconnect", "yes", "connection.autoconnect-priority", "100"]
            if fw:
                settings += ["connection.zone", "trusted"]
            if PROFILE in exists:
                run(["nmcli", "connection", "modify", PROFILE, *settings], sudo=True)
            else:
                run(["nmcli", "connection", "add", "type", "ethernet", "con-name", PROFILE,
                     "ifname", self.iface, *settings[2:]], sudo=True)
            others = self._other_profiles()
            if others:
                self.ui.info(f"Other NetworkManager profiles can also use {self.iface}: {', '.join(others)}. "
                             f"'{PROFILE}' has a higher autoconnect priority, and the script re-activates "
                             f"it whenever the address goes missing.")
            self._nm_up()
            self.ui.ok(f"NetworkManager profile '{PROFILE}': {self.iface} = {self.pc_ip}/{self.prefix} "
                       f"(no gateway, never the default route{', firewall zone trusted' if fw else ''})")
        else:
            run(["ip", "link", "set", self.iface, "up"], sudo=True)
            if not self.has_ip():
                run(["ip", "addr", "add", f"{self.pc_ip}/{self.prefix}", "dev", self.iface], sudo=True)
                self._ip_added = True
            if fw:
                run(["firewall-cmd", "--zone=trusted", "--change-interface=" + self.iface], sudo=True)
                self._fw_added = True
            self.ui.ok(f"{self.iface} = {self.pc_ip}/{self.prefix} (set with 'ip addr'; not NetworkManager-managed)")
        if not fw:
            ufw = which("ufw") and run(["systemctl", "is-active", "ufw"], check=False).stdout.strip() == "active"
            if ufw:
                self.ui.warn(f"ufw is active. If transfers fail, allow TFTP/DHCP on this link: "
                             f"sudo ufw allow in on {self.iface}")

    def _other_profiles(self) -> list[str]:
        p = run(["nmcli", "-t", "-f", "NAME,TYPE", "connection", "show"], check=False)
        names = []
        for line in p.stdout.splitlines():
            name, _, ctype = line.rpartition(":")
            if ctype != "802-3-ethernet" or name == PROFILE:
                continue
            ifn = run(["nmcli", "-g", "connection.interface-name", "connection", "show", name], check=False).stdout.strip()
            if ifn in ("", self.iface):
                names.append(name)
        return names

    def _nm_up(self) -> bool:
        # Fails harmlessly with "no carrier" while the switch is off; NM then activates the
        # profile itself when the link comes up (autoconnect, highest priority).
        p = run(["nmcli", "--wait", "8", "connection", "up", PROFILE, "ifname", self.iface], sudo=True, check=False)
        return p.returncode == 0

    def has_ip(self) -> bool:
        for a in _ip_json("-4", "addr", "show", "dev", self.iface):
            for ai in a.get("addr_info", []):
                if ai.get("local") == self.pc_ip:
                    return True
        return False

    def carrier(self) -> bool:
        return _read(f"/sys/class/net/{self.iface}/carrier") == "1"

    def ensure_ip(self, wait: float = 45) -> bool:
        """Make sure the PC has its address on the link (re-activating the profile if another
        one grabbed the interface). Returns False if it couldn't within `wait` seconds."""
        deadline = time.time() + wait
        tried = 0.0
        while time.time() < deadline:
            if self.has_ip() and self.carrier():
                return True
            if time.time() - tried > 10:
                tried = time.time()
                if self.use_nm:
                    if self.carrier():
                        self._nm_up()
                elif not self.has_ip():
                    run(["ip", "addr", "add", f"{self.pc_ip}/{self.prefix}", "dev", self.iface], sudo=True, check=False)
                    self._ip_added = True
            time.sleep(1)
        return self.has_ip() and self.carrier()

    # --------------------------------------------------------------- teardown
    def teardown(self, remove: bool) -> None:
        if self.use_nm:
            if remove:
                run(["nmcli", "connection", "delete", PROFILE], sudo=True, check=False)
                self.ui.ok(f"Removed NetworkManager profile '{PROFILE}'.")
            else:
                self.ui.info(f"Kept NetworkManager profile '{PROFILE}' (remove later: sudo nmcli connection delete {PROFILE}).")
            return
        if self._fw_added:
            run(["firewall-cmd", "--zone=trusted", "--remove-interface=" + self.iface], sudo=True, check=False)
        if remove and self._ip_added:
            run(["ip", "addr", "del", f"{self.pc_ip}/{self.prefix}", "dev", self.iface], sudo=True, check=False)


def firewalld_running() -> bool:
    return bool(which("firewall-cmd")) and run(["firewall-cmd", "--state"], check=False).stdout.strip() == "running"


def remove_profile_only() -> bool:
    """For --cleanup: delete the profile from an earlier run, if present."""
    if not nm_available():
        return False
    names = run(["nmcli", "-t", "-f", "NAME", "connection", "show"], check=False).stdout.splitlines()
    if PROFILE in names:
        run(["nmcli", "connection", "delete", PROFILE], sudo=True, check=False)
        return True
    return False


def ping(ip: str, iface: str, count: int = 3, timeout: int = 1) -> int:
    """Return packet loss in percent (100 if ping fails to run)."""
    p = run(["ping", "-n", "-c", str(count), "-W", str(timeout), "-I", iface, ip], check=False,
            timeout=count * (timeout + 1) + 5)
    import re
    m = re.search(r"(\d+(?:\.\d+)?)% packet loss", p.stdout)
    return int(float(m.group(1))) if m else 100
