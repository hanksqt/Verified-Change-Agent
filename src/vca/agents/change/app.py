"""The change agent's A2A server on 127.0.0.1:8301 (Section 3.13), started by `make services-up`.

Like the verifier it answers only Host 127.0.0.1, since the card has no security scheme. Before it
takes a task it settles every change a stopped agent left unfinished.
"""

import importlib.metadata
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from vca.agents import NoBrowsers
from vca.agents.change.executor import ChangeExecutor

PORT = 8301
URL = f"http://127.0.0.1:{PORT}/"
SKILLS = [
    AgentSkill(id="fabric-change", name="Fabric change",
               description="Plans a change from a sentence or an intent, checks it, waits for an "
                           "approval that quotes the plan hash, then applies, verifies and "
                           "confirms it, or rolls it back.",
               tags=["change", "approve", "apply", "verify"],
               input_modes=["text/plain", "application/json"],
               output_modes=["application/json", "text/plain"]),
    AgentSkill(id="fabric-status", name="Fabric status",
               description="The latest changes and their states, and the services in the source "
                           "of truth. Send the data part {kind: status}.",
               tags=["status"], input_modes=["application/json"],
               output_modes=["application/json"]),
]  # fmt: skip


def card(url: str = URL) -> AgentCard:
    return AgentCard(
        name="VCA Change Agent",
        description="Turns an operator's request into a verified fabric change: plan, pre-check, "
        "human approval bound to the plan hash, commit-confirmed apply, post-check, then confirm "
        "or roll back.",
        version=importlib.metadata.version("verified-change-agent"),
        supported_interfaces=[
            AgentInterface(url=url, protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        capabilities=AgentCapabilities(streaming=True),
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["application/json", "text/plain"],
        skills=SKILLS,
    )


def app(executor: ChangeExecutor | None = None, url: str = URL) -> Starlette:
    executor = executor or ChangeExecutor(Path.cwd())
    served = card(url)
    handler = DefaultRequestHandler(agent_executor=executor, task_store=executor.store,
                                    agent_card=served)  # fmt: skip

    @asynccontextmanager
    async def lifespan(_):
        await executor.startup()
        yield

    return Starlette(
        routes=create_agent_card_routes(served) + create_jsonrpc_routes(handler, rpc_url="/"),
        middleware=[
            Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"]),
            Middleware(NoBrowsers),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    uvicorn.run(app(), host="127.0.0.1", port=PORT, log_level="info")


if __name__ == "__main__":
    main()
