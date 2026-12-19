"""Load and validate the source of truth in sot/: JSON Schema first, then cross references."""

import ipaddress
import json
from dataclasses import dataclass
from pathlib import Path

import jsonschema
import yaml


class SotError(ValueError):
    """The source of truth is invalid. The message names the file and the field."""


@dataclass(frozen=True)
class Sot:
    fabric: dict
    baseline: dict


def load(root: Path) -> Sot:
    base = Path(root) / "sot"
    fabric = _load(base, "fabric")
    baseline = _load(base, "baseline")
    problems = _fabric_problems(fabric) + _baseline_problems(baseline, fabric)
    if problems:
        raise SotError("; ".join(problems))
    return Sot(fabric, baseline)


def switch_roles(fabric: dict, members: list[str] | None = None) -> dict[str, str]:
    """Switch name to "spine" or "leaf", spines first. Underlay links put the spine on side a.

    With members, only underlay links between those devices count (a Containerlab profile).
    """
    links = [
        link
        for link in fabric["links"]
        if link["purpose"] == "underlay"
        and (members is None or {_device(link["a"]), _device(link["b"])} <= set(members))
    ]
    roles = dict.fromkeys((_device(link["a"]) for link in links), "spine")
    return roles | dict.fromkeys((_device(link["b"]) for link in links), "leaf")


def _device(endpoint: str) -> str:
    return endpoint.split(":", 1)[0]


def _load(base: Path, name: str) -> dict:
    path = base / f"{name}.yaml"
    try:
        data = yaml.safe_load(path.read_text())
        schema = json.loads((base / "schemas" / f"{name}.schema.json").read_text())
    except (OSError, yaml.YAMLError, json.JSONDecodeError) as e:
        raise SotError(f"{path.name}: {e}") from e
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    errors = sorted(validator.iter_errors(data), key=lambda e: [str(p) for p in e.path])
    if errors:
        raise SotError(
            "; ".join(
                f"{path.name}: {'/'.join(str(p) for p in e.path) or '(top)'}: {e.message}"
                for e in errors
            )
        )
    return data


def _bad_interface(value: str) -> bool:
    try:
        ipaddress.IPv4Interface(value)
    except ValueError:
        return True
    return False


def _bad_network(value: str) -> bool:
    try:
        ipaddress.IPv4Network(value)
    except ValueError:
        return True
    return False


def _fabric_problems(fabric: dict) -> list[str]:
    devices = fabric["devices"]
    problems = []
    if _bad_network(fabric["mgmt"]["subnet"]):
        problems.append(f"fabric.yaml: mgmt/subnet: not a network: {fabric['mgmt']['subnet']}")
    for name, dev in devices.items():
        if "loopback" in dev and _bad_interface(dev["loopback"]):
            problems.append(f"fabric.yaml: devices/{name}/loopback: bad prefix {dev['loopback']}")
        if "segment" in dev and dev["segment"] not in fabric["segments"]:
            problems.append(f"fabric.yaml: devices/{name}: unknown segment {dev['segment']}")
    for name, seg in fabric["segments"].items():
        if _bad_network(seg["subnet"]):
            problems.append(f"fabric.yaml: segments/{name}/subnet: not a network: {seg['subnet']}")
    seen = set()
    for link in fabric["links"]:
        lid = link["id"]
        if lid in seen:
            problems.append(f"fabric.yaml: link {lid}: duplicate id")
        seen.add(lid)
        for side in ("a", "b"):
            device = link[side].split(":", 1)[0]
            if device not in devices:
                problems.append(f"fabric.yaml: link {lid}: unknown device {device} in {side}")
            ip = link.get(f"{side}_ip")
            if ip is not None and _bad_interface(ip):
                problems.append(f"fabric.yaml: link {lid}: bad address {ip} in {side}_ip")
    for profile, members in fabric["profiles"].items():
        for device in members:
            if device not in devices:
                problems.append(f"fabric.yaml: profiles/{profile}: unknown device {device}")
    return problems


def _baseline_problems(baseline: dict, fabric: dict) -> list[str]:
    problems = []
    for name, ps in baseline["prefix_sets"].items():
        if _bad_network(ps["prefix"]):
            problems.append(f"baseline.yaml: prefix_sets/{name}: not a network: {ps['prefix']}")
    for name, policy in baseline["policies"].items():
        if policy["prefix_set"] not in baseline["prefix_sets"]:
            problems.append(f"baseline.yaml: policies/{name}: unknown prefix-set")
    for key, policy in baseline["groups"]["underlay"].items():
        if policy not in baseline["policies"]:
            problems.append(f"baseline.yaml: groups/underlay/{key}: unknown policy {policy}")
    for name, user in baseline["users"].items():
        if user["role"] not in baseline["roles"]:
            problems.append(f"baseline.yaml: users/{name}: unknown role {user['role']}")
    wan = baseline["wan"]
    if wan["device"] not in fabric["devices"]:
        problems.append(f"baseline.yaml: wan/device: unknown device {wan['device']}")
    if wan["link"] not in {link["id"] for link in fabric["links"]}:
        problems.append(f"baseline.yaml: wan/link: unknown link {wan['link']}")
    if _bad_network(wan["announce"]):
        problems.append(f"baseline.yaml: wan/announce: not a network: {wan['announce']}")
    return problems
