import pytest

from vca import paths
from vca.device.pathparse import elements


@pytest.mark.parametrize("spec", paths.PATHS, ids=lambda s: s.name)
def test_every_pattern_parses_and_names_its_release_roles_and_use(spec):
    assert elements(spec.pattern)
    assert spec.release == "26.7.2"
    assert spec.roles and set(spec.roles) <= {"spine", "leaf"}
    assert spec.note


def test_names_are_unique_and_lookup_finds_them():
    names = [s.name for s in paths.PATHS]
    assert len(names) == len(set(names))
    assert paths.by_name("bgp_neighbors").pattern.endswith("/neighbor[peer-address=*]")
    with pytest.raises(KeyError, match="nope"):
        paths.by_name("nope")


def test_the_check_paths_of_section_3_10_are_all_in_the_catalog():
    patterns = {s.pattern for s in paths.PATHS}
    assert {
        "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=*]",
        "/network-instance[name=mac-*]",
        "/tunnel-interface[name=vxlan1]/vxlan-interface[index=*]/bridge-table"
        "/multicast-destinations/destination[vtep=*][vni=*]",
        "/network-instance[name=mac-*]/bridge-table/mac-table/mac[address=*]",
        "/network-instance[name=ipvrf-*]/route-table/ipv4-unicast"
        "/route[ipv4-prefix=*][route-type=*][route-owner=*][id=*][origin-network-instance=*]",
        "/system/configuration/commit[id=*]",
        "/system/configuration/last-change",
    } <= patterns
