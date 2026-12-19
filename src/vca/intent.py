"""Intent models (Section 3.7): the only thing the brain can produce.

Validators cover the catalog rules of Section 3.6 (ranges and names). Rules that need the source of
truth or the devices (leaf only, host ports, conflicts) are P1 policy checks, not part of the model.
The numbers that follow from one another are derived here and nowhere else.
"""

import json
import uuid
from ipaddress import IPv4Address, IPv4Interface
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

NAME = r"^[a-z][a-z0-9-]{0,23}$"
DEVICE = r"^[a-z][a-z0-9-]{0,30}$"
PORT = r"^ethernet-1/[0-9]{1,2}$"
RESERVED_PREFIXES = ("mac-", "ipvrf-")
L2_VNI_BASE, L3_VNI_BASE, L3_INDEX_BASE = 10000, 50000, 500

Name = Annotated[str, Field(pattern=NAME)]
Device = Annotated[str, Field(pattern=DEVICE)]
Port = Annotated[str, Field(pattern=PORT)]


def check_change_id(change_id: str) -> str:
    """Change ids name files and device commits, so only the canonical UUIDv7 form passes."""
    try:
        parsed = uuid.UUID(change_id)
    except ValueError, TypeError, AttributeError:
        parsed = None
    if parsed is None or parsed.version != 7 or str(parsed) != change_id:
        raise ValueError(f"change id must be a UUIDv7, got {change_id!r}")
    return change_id


def _unique(items: list, what: str) -> list:
    seen = set()
    for item in items:
        if item in seen:
            raise ValueError(f"{what} {item} is listed twice")
        seen.add(item)
    return items


def _service_name(name: str) -> str:
    if name.startswith(RESERVED_PREFIXES):
        raise ValueError(f"name must not start with {' or '.join(RESERVED_PREFIXES)}")
    return name


class _Intent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    change_id: str | None = None
    requested_by: str | None = Field(None, max_length=64)
    reason: str = Field("", max_length=500)

    @field_validator("change_id")
    @classmethod
    def _change_id(cls, value: str | None) -> str | None:
        return None if value is None else check_change_id(value)


class Member(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    device: Device
    port: Port


class L2Segment(_Intent):
    type: Literal["l2_segment"]
    action: Literal["create", "delete"]
    name: Name
    vlan: int = Field(ge=2, le=4000)
    vni: int | None = Field(None, ge=10000, le=19999)
    members: list[Member] = Field(min_length=1, max_length=3)

    _name = field_validator("name")(_service_name)

    @field_validator("members")
    @classmethod
    def _members(cls, value: list[Member]) -> list[Member]:
        _unique([(m.device, m.port) for m in value], "member")
        return value

    @model_validator(mode="after")
    def _default_vni(self) -> L2Segment:
        if self.vni is None:
            object.__setattr__(self, "vni", L2_VNI_BASE + self.vlan)
        return self


class L3Tenant(_Intent):
    type: Literal["l3_tenant"]
    action: Literal["create", "delete"]
    name: Name
    l3_vni: int = Field(ge=50000, le=59999)
    segments: list[Name] = Field(min_length=1, max_length=8)
    gateways: dict[str, IPv4Interface]

    _name = field_validator("name")(_service_name)

    @field_validator("segments")
    @classmethod
    def _segments(cls, value: list[str]) -> list[str]:
        return _unique(value, "segment")

    @field_validator("gateways")
    @classmethod
    def _hosts(cls, value: dict[str, IPv4Interface]) -> dict[str, IPv4Interface]:
        for segment, gw in value.items():
            if gw.ip in (gw.network.network_address, gw.network.broadcast_address):
                raise ValueError(f"gateway of {segment} must be a host address, got {gw}")
        return value

    @model_validator(mode="after")
    def _one_gateway_each(self) -> L3Tenant:
        if set(self.gateways) != set(self.segments):
            raise ValueError("give exactly one gateway per segment")
        return self


class PortAttach(_Intent):
    type: Literal["port_attach"]
    segment: Name
    device: Device
    port: Port


class PortDetach(_Intent):
    type: Literal["port_detach"]
    segment: Name
    device: Device
    port: Port


class SpineDrain(_Intent):
    type: Literal["spine_drain"]
    spine: Device


class SpineUndrain(_Intent):
    type: Literal["spine_undrain"]
    spine: Device


class L3Out(_Intent):
    type: Literal["l3_out"]
    tenant: Name
    device: Device
    port: Port
    local_ip: IPv4Interface
    peer_ip: IPv4Address
    peer_as: int = Field(ge=1, le=4294967295)


Intent = Annotated[
    L2Segment | L3Tenant | PortAttach | PortDetach | SpineDrain | SpineUndrain | L3Out,
    Field(discriminator="type"),
]
_ADAPTER = TypeAdapter(Intent)


def parse_intent(data: object) -> Intent:
    return _ADAPTER.validate_python(data)


def json_schema() -> dict:
    return _ADAPTER.json_schema()


def schema_text() -> str:
    return json.dumps(json_schema(), indent=2, sort_keys=True) + "\n"


def mac_vrf(segment: str) -> str:
    return f"mac-{segment}"


def ip_vrf(tenant: str) -> str:
    return f"ipvrf-{tenant}"


def l2_evi(segment: L2Segment) -> int:
    return segment.vlan


def l3_index(l3_vni: int) -> int:
    """vxlan-interface index and EVI of an L3 tenant: 500 plus the tenant number."""
    return L3_INDEX_BASE + (l3_vni - L3_VNI_BASE)


def route_target(asn: int, vni: int) -> str:
    return f"target:{asn}:{vni}"
