"""Config and state trees of a simulated switch: plain names, list entries known by their keys."""

import copy

# Leaves that key a list entry in the trees the code writes and reads. An entry's identity is the
# values of the ones it carries: `interface ethernet-1/1` and `subinterface 100` meet their twins.
LIST_KEYS = (
    "name", "index", "id", "group-name", "peer-address", "afi-safi-name", "ip-prefix",
    "mask-length-range", "address", "vtep", "vni", "route-type", "ipv4-prefix", "route-owner",
    "origin-network-instance",
)  # fmt: skip


def strip(name: str) -> str:
    """`srl_nokia-bgp:bgp` -> `bgp`."""
    return name.split(":")[-1]


def identity(item: dict) -> tuple[tuple[str, object], ...]:
    return tuple((k, str(item[k])) for k in LIST_KEYS
                 if k in item and not isinstance(item[k], (dict, list)))  # fmt: skip


def merge(dst: dict, src: dict) -> None:
    """Merge src into dst as a gNMI update does: containers recurse, list entries meet by key,
    anything else is replaced."""
    for raw, value in src.items():
        key = strip(raw)
        old = dst.get(key)
        if isinstance(value, dict) and isinstance(old, dict):
            merge(old, value)
        elif _entries(value) and _entries(old):
            for item in value:
                twin = next((o for o in old if identity(o) == identity(item)), None)
                if twin is None:
                    old.append(copy.deepcopy(item))
                else:
                    merge(twin, item)
        else:
            dst[key] = copy.deepcopy(value)


def _entries(value: object) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(i, dict) and identity(i) for i in value)
    )
