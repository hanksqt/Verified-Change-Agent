"""The fabric before a change (P5), so C7 can tell what else moved: run/snapshots/<id>.json."""

import dataclasses
import hashlib
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pydantic

from vca.changeset import canonical
from vca.checks.core import Reader
from vca.device.values import strip_modules
from vca.intent import parse_intent
from vca.paths import by_name
from vca.sot import Sot, switch_roles


class SnapshotError(ValueError):
    """A snapshot file that is missing, broken or from another lab."""


def take(reader: Reader, fabric: dict, nodes: list[str]) -> dict:
    roles = switch_roles(fabric)
    devices = {node: _device(reader, node, roles[node]) for node in nodes}
    taken = datetime.now(UTC).isoformat(timespec="milliseconds")
    return {"id": str(uuid.uuid7()), "taken": taken, "lab": fabric["lab"], "devices": devices}


def _has(name: str, role: str) -> bool:
    return role in by_name(name).roles


def _count(entries, key: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for e in entries:
        counts[e.keys[key]] = counts.get(e.keys[key], 0) + 1
    return dict(sorted(counts.items()))


def _device(reader: Reader, node: str, role: str) -> dict:
    sessions = {
        e.keys["peer-address"]: {
            "state": e.value.get("session-state"),
            "last_established": e.value.get("last-established"),
            "transitions": int(e.value.get("established-transitions") or 0),
        }
        for e in reader.read(node, "bgp_neighbors")
    }
    routes = {"default": len(reader.read(node, "default_routes"))}
    device = {"sessions": sessions, "routes": routes}
    if _has("imet", role):
        device["imet"] = _count(reader.read(node, "imet"), "vni")
        device["macs"] = _count(reader.read(node, "mac_table"), "name")
        routes |= _count(reader.read(node, "ipvrf_routes"), "name")
    device["config"] = {
        e.keys["name"]: hashlib.sha256(canonical(strip_modules(e.value))).hexdigest()
        for e in reader.read(node, "ni_config")
    }
    commits = [int(e.keys["id"]) for e in reader.read(node, "commits")]
    device["last_commit"] = max(commits, default=0)
    return device


def save(snapshot: dict, run_dir: Path) -> Path:
    path = Path(run_dir) / "snapshots" / f"{snapshot['id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot, indent=1, sort_keys=True) + "\n")
    return path


def load(path: Path, fabric: dict) -> dict:
    path = Path(path)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        raise SnapshotError(f"no snapshot at {path}") from None
    except ValueError:
        raise SnapshotError(f"{path} is not a snapshot") from None
    if not isinstance(data, dict) or not {"id", "taken", "lab", "devices"} <= set(data):
        raise SnapshotError(f"{path} is not a snapshot")
    if not isinstance(data["devices"], dict):
        raise SnapshotError(f"{path} is not a snapshot")
    if data["lab"] != fabric["lab"]:
        raise SnapshotError(f"{path} is from lab {data['lab']}, not {fabric['lab']}")
    unknown = sorted(set(data["devices"]) - set(switch_roles(fabric)))
    if unknown:
        raise SnapshotError(f"{path} names switches not in the fabric: {', '.join(unknown)}")
    return data


def with_sot(snapshot: dict, sot: Sot) -> dict:
    """Keep the SoT services in the baseline: by the time `vca verify post` runs, the change has
    rewritten sot/services, and the post-checks need the SoT from before it."""
    services = {n: s.model_dump(mode="json") for n, s in sot.services.items()}
    kept = {"services": services, "placement": sot.placement, "drained": sorted(sot.drained)}
    return snapshot | {"sot": kept}


def sot_before(snapshot: dict, current: Sot) -> Sot:
    """`current` with the services, placement and drained spines the snapshot kept."""
    try:
        saved = snapshot["sot"]
        services = {n: parse_intent(v) for n, v in saved["services"].items()}
        placement = {n: [str(d) for d in v] for n, v in saved["placement"].items()}
        # Snapshots taken before drains were recorded hold no list; the SoT's is the best guess.
        drained = frozenset(str(s) for s in saved.get("drained", current.drained))
    except KeyError, TypeError, AttributeError, pydantic.ValidationError:
        raise SnapshotError(
            "the snapshot holds no SoT services; take it with vca verify pre"
        ) from None
    return dataclasses.replace(current, services=services, placement=placement, drained=drained)
