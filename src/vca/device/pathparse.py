"""String paths like `/interface[name=ethernet-1/1]/subinterface[index=0]` to gNMI Paths and back.

Brackets are read before slashes, so key values may hold `/`, `.`, `:` and spaces. Inside a value,
`\\`, `[` and `]` are escaped with a backslash.
"""

from vca.device._gen import gnmi_pb2


def elements(path: str) -> list[tuple[str, dict[str, str]]]:
    """Parse a path into (name, keys) pairs, keys in the order written."""
    if not path.startswith("/"):
        raise ValueError(f"path must start with '/': {path!r}")
    if path == "/":
        return []
    out = []
    i, n = 1, len(path)
    while True:
        start = i
        while i < n and path[i] not in "/[":
            if path[i] in "]=":
                raise ValueError(f"unexpected {path[i]!r} at {i} in {path!r}")
            i += 1
        if i == start:
            raise ValueError(f"empty element at {start} in {path!r}")
        name, keys = path[start:i], {}
        while i < n and path[i] == "[":
            key_start = i + 1
            i = path.find("=", key_start)
            if i < 0 or any(c in path[key_start:i] for c in "[]/") or i == key_start:
                raise ValueError(f"bad key at {key_start} in {path!r}")
            key = path[key_start:i]
            i += 1
            value = []
            while i < n and path[i] != "]":
                if path[i] == "\\":
                    i += 1
                    if i == n:
                        raise ValueError(f"dangling escape in {path!r}")
                value.append(path[i])
                i += 1
            if i == n:
                raise ValueError(f"missing ']' in {path!r}")
            if key in keys:
                raise ValueError(f"duplicate key {key!r} in {path!r}")
            keys[key] = "".join(value)
            i += 1
        out.append((name, keys))
        if i == n:
            return out
        if path[i] != "/" or i + 1 == n:
            raise ValueError(f"unexpected {path[i]!r} at {i} in {path!r}")
        i += 1


def parse(path: str) -> gnmi_pb2.Path:
    return gnmi_pb2.Path(
        elem=[gnmi_pb2.PathElem(name=name, key=keys) for name, keys in elements(path)]
    )


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def to_string(path: gnmi_pb2.Path) -> str:
    """Keys come out sorted by name: proto maps do not keep the order they were written in."""
    return "/" + "/".join(
        e.name + "".join(f"[{k}={_escape(e.key[k])}]" for k in sorted(e.key)) for e in path.elem
    )
