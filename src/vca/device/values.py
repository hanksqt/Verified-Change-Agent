"""Turn gNMI answers into entries: one per list member a path pattern names.

SR Linux answers a Get with one update whose path is the deepest concrete prefix of the request and
whose JSON_IETF value holds the subtree below it; a Subscribe answers with one update per member.
Both are walked the same way. Member names may carry a module prefix (`srl_nokia-bgp:bgp`), and so
may identityref values (`srl_nokia-common:bgp`). Matching ignores both prefixes; entries drop the
member name prefixes and keep the raw values, for evidence.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatchcase

from vca.device.pathparse import elements


@dataclass(frozen=True)
class Entry:
    keys: dict[str, str]
    value: object


def _bare(name: str) -> str:
    return name.split(":", 1)[1] if ":" in name else name


def strip_modules(value: object) -> object:
    """Drop module prefixes from member names, recursively. Values are left alone."""
    if isinstance(value, dict):
        return {_bare(k): strip_modules(v) for k, v in value.items()}
    if isinstance(value, list):
        return [strip_modules(v) for v in value]
    return value


def _matches(actual: str, pattern: str) -> bool:
    return fnmatchcase(actual, pattern) or (":" in actual and fnmatchcase(_bare(actual), pattern))


def _keys_match(actual: dict[str, str], wanted: dict[str, str]) -> bool:
    return all(k in actual and _matches(actual[k], v) for k, v in wanted.items())


def _walk(node: object, rest: list, keys: dict[str, str]):
    if not rest:
        yield Entry(keys, node)
        return
    if not isinstance(node, dict):
        return
    (name, wanted), tail = rest[0], rest[1:]
    if name not in node:
        return
    child = node[name]
    if not wanted:
        yield from _walk(child, tail, keys)
        return
    for item in child if isinstance(child, list) else [child]:
        item_keys = {k: str(item[k]) for k in wanted if isinstance(item, dict) and k in item}
        if _keys_match(item_keys, wanted):
            yield from _walk(item, tail, keys | item_keys)


def entries(updates: list[tuple[str, object]], pattern: str) -> list[Entry]:
    """Entries of `pattern` in (path, value) updates. ValueError for an update of another path."""
    want = elements(pattern)
    found = []
    for path, value in updates:
        got = [(_bare(name), keys) for name, keys in elements(path)]
        if len(got) > len(want) or any(
            g_name != w_name or not _keys_match(g_keys, w_keys)
            for (g_name, g_keys), (w_name, w_keys) in zip(got, want, strict=False)
        ):
            raise ValueError(f"update path {path} does not match pattern {pattern}")
        keys = {k: v for _, g_keys in got for k, v in g_keys.items()}
        found += _walk(strip_modules(value), want[len(got) :], keys)
    return found


def parse_date_and_time(text: str) -> datetime:
    """SR Linux `date-and-time-delta` leaves are RFC 3339 strings over gNMI. Returns aware UTC."""
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError(f"no time zone in {text!r}")
    return parsed.astimezone(UTC)
