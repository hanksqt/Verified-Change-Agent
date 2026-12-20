"""Load and validate the source of truth in sot/: JSON Schema first, then cross references."""

import ipaddress
import json
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema
import pydantic
import yaml

from vca.intent import L2Segment, L3Tenant, parse_intent

Service = L2Segment | L3Tenant


class SotError(ValueError):
    """The source of truth is invalid. The message names the file and the field."""


@dataclass(frozen=True)
class Sot:
    fabric: dict
    baseline: dict
    services: dict[str, Service] = field(default_factory=dict)  # created by the agent only
    # Segment name to every leaf that holds its MAC-VRF, which outlives a port detach (Section 3.7).
    placement: dict[str, list[str]] = field(default_factory=dict)
    # Spines a confirmed drain took out of service until an undrain (sot/drained.yaml).
    drained: frozenset[str] = frozenset()


def load(root: Path) -> Sot:
    base = Path(root) / "sot"
    fabric = _load(base, "fabric")
    baseline = _load(base, "baseline")
    problems = _fabric_problems(fabric) + _baseline_problems(baseline, fabric)
    if problems:
        raise SotError("; ".join(problems))
    services, placement = _load_services(base / "services")
    return Sot(fabric, baseline, services, placement, _load_drained(base / DRAINED, fabric))


DRAINED = "drained.yaml"


def _load_drained(path: Path, fabric: dict) -> frozenset[str]:
    if not path.exists():
        return frozenset()
    try:
        data = yaml.safe_load(path.read_text())
    except yaml.YAMLError as e:
        raise SotError(f"{DRAINED}: not YAML: {e}") from None
    if not isinstance(data, dict) or set(data) - {"spines"}:
        raise SotError(f"{DRAINED}: only spines may be set")
    spines = data.get("spines")
    if not isinstance(spines, list) or not all(isinstance(s, str) for s in spines):
        raise SotError(f"{DRAINED}: spines must list spine names")
    roles = switch_roles(fabric)
    for name in spines:
        if roles.get(name) != "spine":
            raise SotError(f"{DRAINED}: {name} is not a spine")
    return frozenset(spines)


def save_drained(root: Path, spines: set[str]) -> None:
    """Write the drained spines, or remove the file when none is left."""
    path = Path(root) / "sot" / DRAINED
    if not spines:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_suffix(".tmp")
    tmp.write_text(yaml.safe_dump({"spines": sorted(spines)}))
    tmp.replace(path)


def _member_devices(service: Service) -> set[str]:
    return {m.device for m in service.members} if isinstance(service, L2Segment) else set()


def _load_services(directory: Path) -> tuple[dict[str, Service], dict[str, list[str]]]:
    """Each sot/services/<name>.yaml holds the create intent of one live service, and for a
    segment the `placement` of its MAC-VRF."""
    services, placement = {}, {}
    for path in sorted(directory.glob("*.yaml")):
        where = f"services/{path.name}"
        try:
            data = yaml.safe_load(path.read_text())
            where_placed = data.pop("placement", None) if isinstance(data, dict) else None
            parsed = parse_intent(data)
        except yaml.YAMLError as e:
            raise SotError(f"{where}: {e}") from None
        except pydantic.ValidationError as e:
            errors = "; ".join(
                f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors()
            )
            raise SotError(f"{where}: {errors}") from None
        if not isinstance(parsed, Service) or parsed.action != "create":
            raise SotError(f"{where}: must hold an l2_segment or l3_tenant create intent")
        if parsed.name != path.stem:
            raise SotError(f"{where}: must be named after its service, {parsed.name}.yaml")
        if isinstance(parsed, L2Segment):
            placed = set(where_placed or []) | _member_devices(parsed)
            if not all(isinstance(d, str) for d in placed):
                raise SotError(f"{where}: placement must list device names")
            placement[parsed.name] = sorted(placed)
        elif where_placed is not None:
            raise SotError(f"{where}: only a segment has a placement")
        services[parsed.name] = parsed
    return services, placement


def save_service(root: Path, service: Service, placement: list[str] | None = None) -> Path:
    """Write a live service. A segment's placement keeps every leaf given plus its members."""
    path = Path(root) / "sot" / "services" / f"{service.name}.yaml"
    data = service.model_dump(mode="json", exclude={"change_id", "requested_by", "reason"})
    if isinstance(service, L2Segment):
        data["placement"] = sorted(set(placement or []) | _member_devices(service))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=True))
    tmp.replace(path)
    return path


def remove_service(root: Path, name: str) -> None:
    (Path(root) / "sot" / "services" / f"{name}.yaml").unlink(missing_ok=True)


def record_change(root: Path, wanted) -> None:
    """Keep sot/services/ and sot/drained.yaml in step with a change the devices confirmed."""
    current = load(root)
    if wanted.type in ("l2_segment", "l3_tenant"):
        if wanted.action == "create":
            save_service(root, wanted)
        else:
            remove_service(root, wanted.name)
    elif wanted.type in ("port_attach", "port_detach"):
        seg = current.services[wanted.segment]
        member = {"device": wanted.device, "port": wanted.port}
        members = [m.model_dump() for m in seg.members]
        members = (
            members + [member]
            if wanted.type == "port_attach"
            else [m for m in members if m != member]
        )
        updated = parse_intent(seg.model_dump(mode="json") | {"members": members})
        placement = current.placement.get(seg.name, []) + [wanted.device]
        save_service(root, updated, placement=placement)
    elif wanted.type == "spine_drain":
        save_drained(root, set(current.drained) | {wanted.spine})
    elif wanted.type == "spine_undrain":
        save_drained(root, set(current.drained) - {wanted.spine})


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
