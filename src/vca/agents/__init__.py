"""A2A agents: the verifier (Phase 8) and the change agent (Phase 9)."""

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send


class NoBrowsers:
    """Refuse every request that carries an Origin header. Browsers send one on each POST and our
    a2a clients never do. The cards have no security scheme past the 127.0.0.1 Host check, so
    without this a web page the operator has open could send the agent a change."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and any(name == b"origin" for name, _ in scope["headers"]):
            await PlainTextResponse("browsers may not call this agent", 403)(scope, receive, send)
            return
        await self.app(scope, receive, send)
