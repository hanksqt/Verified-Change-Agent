import random
import string

import pytest

from vca.device import pathparse
from vca.device._gen import gnmi_pb2


def elem(name, /, **keys):
    return gnmi_pb2.PathElem(name=name, key=keys)


def test_a_key_with_slashes_stays_one_element():
    path = pathparse.parse("/interface[name=ethernet-1/1]/subinterface[index=100]")
    assert path == gnmi_pb2.Path(
        elem=[elem("interface", name="ethernet-1/1"), elem("subinterface", index="100")]
    )


def test_an_element_with_several_keys_keeps_all_of_them():
    path = pathparse.parse("/a/destination[vtep=10.0.0.2][vni=10100]/b")
    assert path.elem[1] == elem("destination", vtep="10.0.0.2", vni="10100")
    assert [e.name for e in path.elem] == ["a", "destination", "b"]


def test_escaped_brackets_and_backslashes_in_a_value_are_kept():
    text = r"/system/information/location[x=a\]b\[c\\d]"
    assert pathparse.parse(text).elem[2].key["x"] == "a]b[c\\d"
    assert pathparse.to_string(pathparse.parse(text)) == text


def test_root_is_an_empty_path():
    assert pathparse.parse("/") == gnmi_pb2.Path()
    assert pathparse.to_string(gnmi_pb2.Path()) == "/"


def test_elements_keep_the_key_order_written():
    assert pathparse.elements("/r[z=1][a=2]") == [("r", {"z": "1", "a": "2"})]


def test_to_string_sorts_keys_because_proto_maps_have_no_order():
    path = gnmi_pb2.Path(elem=[elem("route", **{"route-type": "*", "ipv4-prefix": "*"})])
    assert pathparse.to_string(path) == "/route[ipv4-prefix=*][route-type=*]"


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "a/b",
        "/a/",
        "//a",
        "/a[k]",
        "/a[=v]",
        "/a[k=v",
        "/a]b",
        "/a[k=v]x",
        "/a[k=v\\",
        "/a[k=1][k=2]",
    ],
)
def test_malformed_paths_raise_value_error(bad):
    with pytest.raises(ValueError):
        pathparse.parse(bad)


NAME = string.ascii_lowercase + string.digits + "-_:"
VALUE = string.ascii_letters + string.digits + "/.:-_ =*[]\\"


def random_path(rng):
    parts = []
    for _ in range(rng.randint(1, 6)):
        name = rng.choice(string.ascii_lowercase) + "".join(rng.choices(NAME, k=rng.randint(0, 8)))
        keys = sorted(
            {
                rng.choice(string.ascii_lowercase) + "".join(rng.choices(NAME, k=3))
                for _ in range(rng.randint(0, 3))
            }
        )
        part = name
        for key in keys:
            value = "".join(rng.choices(VALUE, k=rng.randint(0, 10)))
            escaped = value.replace("\\", "\\\\").replace("]", "\\]").replace("[", "\\[")
            part += f"[{key}={escaped}]"
        parts.append(part)
    return "/" + "/".join(parts)


def test_two_thousand_generated_paths_round_trip_exactly():
    rng = random.Random(20261219)
    for _ in range(2000):
        text = random_path(rng)
        path = pathparse.parse(text)
        assert pathparse.to_string(path) == text
        assert pathparse.parse(pathparse.to_string(path)) == path
