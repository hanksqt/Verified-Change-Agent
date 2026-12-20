"""The verifier's A2A server on 127.0.0.1:8302 (Section 3.13), started by `make services-up`.

The card has no security scheme (3.13 gives none), so the server answers only Host 127.0.0.1: a
page in a browser cannot reach it through a rebound DNS name.
"""

import importlib.metadata
import logging
from pathlib import Path

import uvicorn
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from vca.agents import NoBrowsers
from vca.agents.verifier.executor import VerifierExecutor

PORT = 8302
URL = f"http://127.0.0.1:{PORT}/"
SKILLS = [
    AgentSkill(id="precheck", name="Pre-check",
               description="P1, P3, P4 and P5 on a stored plan, bound to its plan hash; P5 is the "
                           "baseline snapshot the post-check compares against.",
               tags=["verify", "precheck"], input_modes=["application/json"],
               output_modes=["application/json", "text/plain"]),
    AgentSkill(id="postcheck", name="Post-check",
               description="C1 to C7 on an applied change against its baseline snapshot, inside "
                           "the rollback window.",
               tags=["verify", "postcheck"], input_modes=["application/json"],
               output_modes=["application/json", "text/plain"]),
    AgentSkill(id="drift", name="Drift",
               description="Each switch against the source of truth: config added, changed or "
                           "removed by hand, one check per switch.",
               tags=["verify", "drift"], input_modes=["application/json"],
               output_modes=["application/json", "text/plain"]),
]  # fmt: skip


def card(url: str = URL) -> AgentCard:
    return AgentCard(
        name="VCA Verifier",
        description="Checks fabric changes before approval and after apply, reading the fabric "
        "only through fabric-ro and probe. It never writes.",
        version=importlib.metadata.version("verified-change-agent"),
        supported_interfaces=[
            AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["application/json"],
        default_output_modes=["application/json", "text/plain"],
        skills=SKILLS,
    )


def app(executor: VerifierExecutor | None = None, url: str = URL) -> Starlette:
    served = card(url)
    handler = DefaultRequestHandler(
        agent_executor=executor or VerifierExecutor(Path.cwd()),
        task_store=InMemoryTaskStore(),
        agent_card=served,
    )
    return Starlette(
        routes=create_agent_card_routes(served) + create_jsonrpc_routes(handler, rpc_url="/"),
        middleware=[
            Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"]),
            Middleware(NoBrowsers),
        ],
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    uvicorn.run(app(), host="127.0.0.1", port=PORT, log_level="info")


if __name__ == "__main__":
    main()
