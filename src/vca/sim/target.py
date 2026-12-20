"""VCA_SIM: send the device clients and the probe to the simulator instead of the lab.

The simulator writes run/sim/fabric.json; VCA_SIM names it. Without VCA_SIM nothing changes. A
VCA_SIM that cannot be read is an error, never a quiet fallback to the lab, and every address must
be on 127.0.0.1, so a bad file cannot send the device passwords anywhere else.
"""

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

import pydantic
from pydantic import BaseModel, ConfigDict, field_validator

from vca.device.gnmi import DeviceError

ENV = "VCA_SIM"
LOCAL = "127.0.0.1:"


class SimTargetError(DeviceError):
    pass


class SimTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    gnmi: dict[str, str]
    jsonrpc: dict[str, str]
    ca: Path
    control: str

    @field_validator("gnmi", "jsonrpc")
    @classmethod
    def _local(cls, addresses: dict[str, str]) -> dict[str, str]:
        for node, address in addresses.items():
            if not address.startswith(LOCAL) or not address[len(LOCAL) :].isdigit():
                raise ValueError(f"{node} must be on 127.0.0.1:<port>, not {address}")
        return addresses

    @field_validator("control")
    @classmethod
    def _local_url(cls, url: str) -> str:
        if not url.startswith(f"http://{LOCAL}"):
            raise ValueError(f"the control URL must be on 127.0.0.1, not {url}")
        return url

    @field_validator("ca")
    @classmethod
    def _ca(cls, ca: Path) -> Path:
        if not ca.is_file():
            raise ValueError(f"no CA at {ca}")
        return ca

    def address(self, service: Literal["gnmi", "jsonrpc"], node: str) -> str:
        addresses = self.gnmi if service == "gnmi" else self.jsonrpc
        if node not in addresses:
            raise SimTargetError(f"the simulator does not serve {node}")
        return addresses[node]


def load(env: Mapping[str, str] = os.environ) -> SimTarget | None:
    value = env.get(ENV)
    if not value:
        return None
    try:
        return SimTarget.model_validate(json.loads(Path(value).read_text()))
    except OSError as e:
        raise SimTargetError(f"{ENV}={value}: cannot read it: {e.strerror}") from None
    except json.JSONDecodeError:
        raise SimTargetError(f"{ENV}={value}: not JSON") from None
    except pydantic.ValidationError as e:
        problems = "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
        raise SimTargetError(f"{ENV}={value}: {problems}") from None
