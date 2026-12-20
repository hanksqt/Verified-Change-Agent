"""How the change agent reaches the verifier: one A2A message per check (Section 3.13). The
change agent never marks a check passed; it only reads the verdict the verifier sends."""

import uuid

import httpx
from a2a.client import ClientConfig, create_client
from a2a.helpers import get_data_parts, get_text_parts, new_data_part
from a2a.types import Message, Role, SendMessageRequest, TaskState

from vca.agents.verifier.checks import whole

VERIFIER_URL = "http://127.0.0.1:8302/"
TIMEOUT = 120.0  # a pre-check reads every switch; a post-check polls for up to 45 s, then pings
REASON_LIMIT = 300


class VerifierError(Exception):
    """No verdict came back: the verifier is down, refused the request or failed."""


class Verifier:
    def __init__(self, url: str = VERIFIER_URL, timeout: float = TIMEOUT):
        self.url, self.timeout = url, timeout

    async def ask(self, data: dict, headers: dict[str, str]) -> dict:
        """Send one check request; return its verdict, PASS or FAIL, with its checks."""
        task = None
        try:
            async with httpx.AsyncClient(headers=headers, timeout=self.timeout) as http:
                client = await create_client(self.url, ClientConfig(httpx_client=http,
                                                                    streaming=False))  # fmt: skip
                message = Message(role=Role.ROLE_USER, message_id=str(uuid.uuid4()),
                                  parts=[new_data_part(data)])  # fmt: skip
                try:
                    async for response in client.send_message(SendMessageRequest(message=message)):
                        if response.WhichOneof("payload") == "task":
                            task = response.task
                finally:
                    await client.close()
        except Exception as e:  # down, timed out or not an A2A server: no verdict either way
            raise VerifierError(f"cannot reach the verifier: {type(e).__name__}") from None
        if task is None:
            raise VerifierError("the verifier sent no task")
        if task.status.state != TaskState.TASK_STATE_COMPLETED:
            said = " ".join(get_text_parts(task.status.message.parts)) or "no reason given"
            state = TaskState.Name(task.status.state).removeprefix("TASK_STATE_").lower()
            raise VerifierError(f"the verifier {state} it: {said}"[:REASON_LIMIT])
        found = [d for artifact in task.artifacts for d in get_data_parts(artifact.parts)]
        verdict = whole(found[0]) if found else None
        if not (isinstance(verdict, dict) and verdict.get("verdict") in ("PASS", "FAIL")
                and isinstance(verdict.get("checks"), list)):  # fmt: skip
            raise VerifierError("the verifier sent no verdict")
        return verdict
