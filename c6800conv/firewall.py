"""Firewall handling for the PC<->switch link: firewalld and ufw.

By default nothing is changed: an active firewall is only detected and reported, and the
user decides whether to continue. With --open-firewall, all traffic arriving on the
switch-link interface (and only that interface) is allowed for the run, and the change is
undone afterwards.

Why "all traffic on the interface" rather than ports 67/69: a TFTP transfer continues on
random high ports after the first packet on port 69, and the switch also pings this PC.
The interface is a cable to the switch and nothing else.

    firewalld  the interface goes into the 'trusted' zone. When NetworkManager manages it,
               this is set on the script's own connection profile (NetworkManager would
               otherwise put the interface back in its old zone whenever the link comes up).
    ufw        a rule `allow in on <interface>`, deleted afterwards.
"""
from __future__ import annotations

from .system import run, which

COMMENT = "c6800-convert"


class Firewall:
    name = "firewall"

    @staticmethod
    def active() -> bool:
        raise NotImplementedError

    def allows(self, iface: str) -> bool | None:
        """True if traffic on iface is already allowed, False if not, None if unknown."""
        return None

    def open(self, iface: str) -> str:
        raise NotImplementedError

    def close(self) -> list[str]:
        """Undo open(). Returns problems (empty if everything was undone)."""
        raise NotImplementedError

    def blocked_hint(self, iface: str) -> str:
        return ""


class Firewalld(Firewall):
    name = "firewalld"

    def __init__(self, nm_profile: str | None = None):
        self.nm_profile = nm_profile
        self.iface: str | None = None
        self.prev_zone: str | None = None
        self.runtime_changed = False      # firewall-cmd changed the zone directly (not via the profile)
        self.opened = False

    @staticmethod
    def active() -> bool:
        return bool(which("firewall-cmd")) and \
            run(["firewall-cmd", "--state"], check=False).stdout.strip() == "running"

    @staticmethod
    def zone_of(iface: str) -> str | None:
        p = run(["firewall-cmd", f"--get-zone-of-interface={iface}"], check=False)
        zone = p.stdout.strip()
        return zone if p.returncode == 0 and zone and zone != "no zone" else None

    def allows(self, iface: str) -> bool | None:
        # The script's NetworkManager profile has no zone of its own, so the interface will be in
        # the default zone while it runs, whatever zone another profile gives it right now.
        zone = None if self.nm_profile else self.zone_of(iface)
        if zone is None:
            p = run(["firewall-cmd", "--get-default-zone"], check=False)
            zone = p.stdout.strip() or None
        return True if zone == "trusted" else (False if zone else None)

    def open(self, iface: str) -> str:
        self.iface = iface
        self.prev_zone = self.zone_of(iface)
        if self.nm_profile:
            run(["nmcli", "connection", "modify", self.nm_profile, "connection.zone", "trusted"], sudo=True)
            self.opened = True
            # apply now if the profile is active (otherwise NetworkManager applies it when the link
            # comes up); fall back to a runtime change if NetworkManager can't reapply it
            if run(["nmcli", "device", "reapply", iface], sudo=True, check=False).returncode != 0:
                run(["firewall-cmd", "--zone=trusted", f"--change-interface={iface}"], sudo=True)
                self.runtime_changed = True
            return f"firewalld: {iface} in zone 'trusted' (set on NetworkManager profile '{self.nm_profile}')"
        run(["firewall-cmd", "--zone=trusted", f"--change-interface={iface}"], sudo=True)
        self.opened = True
        self.runtime_changed = True
        return f"firewalld: {iface} moved to zone 'trusted' (runtime only; was {self.prev_zone or 'the default zone'})"

    def _revert_runtime(self, iface: str) -> bool:
        """Take the interface out of 'trusted' with firewall-cmd (back to its old zone, if any)."""
        if self.prev_zone and self.prev_zone != "trusted":
            cmd = ["firewall-cmd", f"--zone={self.prev_zone}", f"--change-interface={iface}"]
        else:
            cmd = ["firewall-cmd", "--zone=trusted", f"--remove-interface={iface}"]
        return run(cmd, sudo=True, check=False).returncode == 0

    def close(self) -> list[str]:
        if not self.opened or not self.iface:
            return []
        iface, problems = self.iface, []
        if self.nm_profile:
            p = run(["nmcli", "connection", "modify", self.nm_profile, "connection.zone", ""], sudo=True, check=False)
            if p.returncode != 0:
                problems.append(f"couldn't clear the zone on NetworkManager profile '{self.nm_profile}' "
                                f"(sudo nmcli connection modify {self.nm_profile} connection.zone '')")
            reapplied = run(["nmcli", "device", "reapply", iface], sudo=True, check=False).returncode == 0
            still = self.zone_of(iface) == "trusted" and self.prev_zone != "trusted"
            if (self.runtime_changed or not reapplied or still) and not self._revert_runtime(iface):
                problems.append(f"couldn't move {iface} out of the firewalld 'trusted' zone")
        elif not self._revert_runtime(iface):
            problems.append(f"couldn't move {iface} out of the firewalld 'trusted' zone")
        if self.zone_of(iface) == "trusted" and self.prev_zone != "trusted":
            problems.append(f"{iface} is still in the firewalld 'trusted' zone; fix with: "
                            f"sudo firewall-cmd --zone=trusted --remove-interface={iface}")
        self.opened = False
        return problems

    def blocked_hint(self, iface: str) -> str:
        return (f"firewalld may block TFTP/DHCP from the switch on {iface}. Re-run with --open-firewall, or "
                f"allow it yourself: sudo firewall-cmd --zone=trusted --change-interface={iface}")


class Ufw(Firewall):
    name = "ufw"

    def __init__(self):
        self.iface: str | None = None
        self.opened = False

    @staticmethod
    def active() -> bool:
        if not which("ufw"):
            return False
        try:
            with open("/etc/ufw/ufw.conf") as f:
                enabled = any(l.strip().lower() == "enabled=yes" for l in f)
        except OSError:
            enabled = False
        svc = run(["systemctl", "is-active", "ufw"], check=False).stdout.strip() == "active"
        return enabled and svc

    def open(self, iface: str) -> str:
        self.iface = iface
        run(["ufw", "allow", "in", "on", iface, "comment", COMMENT], sudo=True)
        self.opened = True
        return f"ufw: added rule 'allow in on {iface}' (removed at the end)"

    def close(self) -> list[str]:
        if not (self.opened and self.iface):
            return []
        self.opened = False
        if run(["ufw", "delete", "allow", "in", "on", self.iface], sudo=True, check=False).returncode != 0:
            return [f"couldn't delete the ufw rule; remove it with: sudo ufw delete allow in on {self.iface}"]
        return []

    def blocked_hint(self, iface: str) -> str:
        return (f"ufw may block TFTP/DHCP from the switch on {iface}. Re-run with --open-firewall, or allow "
                f"it yourself: sudo ufw allow in on {iface}")


def detect(nm_profile: str | None = None) -> list[Firewall]:
    """Active firewalls this script knows how to handle."""
    found: list[Firewall] = []
    if Firewalld.active():
        found.append(Firewalld(nm_profile))
    if Ufw.active():
        found.append(Ufw())
    return found


def other_rules_hint() -> str | None:
    """nftables/iptables rules without a manager can't be inspected without root; just say so."""
    if which("nft") or which("iptables"):
        return ("If TFTP still fails, check for nftables/iptables rules that drop incoming traffic "
                "(sudo nft list ruleset).")
    return None
