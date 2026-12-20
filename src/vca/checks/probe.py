"""Pings from the lab hosts, for C4 and drains. Only hosts and addresses from sot/fabric.yaml.

`docker exec` is root-equivalent on the WSL host, so every argument is checked against the
allow-list before anything runs, and argv is a list (never a shell string).
"""

import ipaddress
import re
import subprocess
import sys
from dataclasses import dataclass

from vca.sim import target as sim_target

COUNTS = re.compile(r"(\d+) packets transmitted, (\d+) (?:packets )?received")
MAX_CONTINUOUS = 600  # seconds, Section 3.12


class ProbeError(ValueError):
    """A probe refused (outside the allow-list) or one that could not run."""


@dataclass(frozen=True)
class PingResult:
    host: str
    target: str
    sent: int
    received: int


def allow_list(fabric: dict) -> tuple[set[str], set[str]]:
    """(hosts, targets): the Linux hosts, and the host and gateway addresses of fabric.yaml."""
    hosts = {name for name, d in fabric["devices"].items() if d.get("kind") == "linux"}
    targets = {
        str(ipaddress.IPv4Interface(link["b_ip"]).ip)
        for link in fabric["links"]
        if link["purpose"] == "host"
    }
    targets |= {str(ipaddress.IPv4Address(s["gateway"])) for s in fabric["segments"].values()}
    return hosts, targets


class Prober:
    def __init__(self, fabric: dict, run=subprocess.run):
        self.lab, self.run = fabric["lab"], run
        self.hosts, self.targets = allow_list(fabric)

    def check(self, host: str, target: str) -> str:
        """The normalized target, or ProbeError when host or target is not allowed."""
        if host not in self.hosts:
            raise ProbeError(f"{host} is not a lab host")
        try:
            ip = str(ipaddress.IPv4Address(target))
        except ValueError:
            raise ProbeError(f"{target!r} is not an IPv4 address") from None
        if ip not in self.targets:
            raise ProbeError(f"{ip} is not in the probe allow-list")
        return ip

    def ping(self, host: str, target: str) -> PingResult:
        return self._ping(host, target, ["-c", "3", "-W", "1"], timeout=15)

    def ping_large(self, host: str, target: str) -> PingResult:
        """One 1472-byte ping with don't-fragment: 1500 bytes on the wire."""
        return self._ping(host, target, ["-c", "1", "-W", "1", "-M", "do", "-s", "1472"], 10)

    def continuous_argv(self, host: str, target: str, seconds: int) -> list[str]:
        """Ten pings a second for `seconds` (Section 3.12); -O prints each unanswered one, so a
        reader can count loss while it runs."""
        if type(seconds) is not int or not 1 <= seconds <= MAX_CONTINUOUS:
            raise ProbeError(f"a continuous ping runs for 1 to {MAX_CONTINUOUS} whole seconds")
        return self._argv(host, target, ["-i", "0.1", "-O", "-W", "1", "-w", str(seconds)])

    def continuous_ping(self, host: str, target: str, seconds: int) -> PingResult:
        argv = self.continuous_argv(host, target, seconds)
        return self._counted(host, argv, seconds + 15)

    def _argv(self, host: str, target: str, options: list[str]) -> list[str]:
        ip = self.check(host, target)
        if sim_target.load():  # the simulator answers from its fabric model, same output lines
            return [sys.executable, "-m", "vca.sim.ping", host, *options, ip]
        return ["docker", "exec", f"clab-{self.lab}-{host}", "ping", *options, ip]

    def _ping(self, host: str, target: str, options: list[str], timeout: int) -> PingResult:
        return self._counted(host, self._argv(host, target, options), timeout)

    def _counted(self, host: str, argv: list[str], timeout: int) -> PingResult:
        ip = argv[-1]
        try:
            done = self.run(argv, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise ProbeError(f"ping from {host} to {ip} timed out after {timeout} s") from None
        found = COUNTS.search(done.stdout or "")
        if found is None:  # docker could not run ping at all; 0 replies would be a lie
            raise ProbeError(f"ping from {host} did not run: {(done.stderr or '').strip()[:200]}")
        return PingResult(host, ip, int(found[1]), int(found[2]))
