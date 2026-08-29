"""DigitalOcean Action Gateway — control-plane session lifecycle.

This module owns only the control plane: creating and destroying an actor-scoped
Action Gateway session and handing back its MCP endpoint. Tool discovery and
execution (the data plane) run entirely over standard MCP through the existing
`coworker/mcp/*` stack — this module never calls a tool directly, so this
integration can never diverge from OpenWorker's normal MCP tool naming, approval
gating, or audit trail (see Action_gateway_integration.md, "SDK Adapter Versus MCP
Adapter").

Session creation goes through the real `pydo` SDK (`pydo.action_gateway`,
`pip install pydo==0.39.0-beta.2` per DigitalOcean's Managed Agents Design Partner
Guide, Aug 2026) rather than a hand-rolled REST call — `pydo` is an optional
dependency (`pip install 'openworker[action-gateway]'`), following the same pattern
as the `boto3`-optional Bedrock provider. `Session.url` is the SDK's own resolved
MCP endpoint, so this module never has to guess between the two endpoint shapes
the guide itself shows inconsistently (`/mcp/session/<id>` vs `/mcp/<id>`).

A pinned toolbelt reference is sent BOTH in the session's `tools=` selection and
as an explicit `permissions.rules` entry — every example DigitalOcean documents
using a toolbelt puts it in a rule; a plain individual tool name in `tools=` is
confirmed working (owner-hit 2026-08-30: toolbelt-only via `tools=` alone
produced a session with no usable tools, no error either), so this module no
longer relies on `tools=` accepting a toolbelt reference on its own.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger("coworker.connectors.action_gateway")

CONNECTOR_NAME = "do-action-gateway"

_INSTALL_HINT = "pydo is not installed — `pip install 'openworker[action-gateway]'`."


class ActionGatewayError(RuntimeError):
    """A DigitalOcean Action Gateway control-plane call failed."""


@dataclass
class ActionGatewaySession:
    session_id: str
    mcp_url: str
    actor_id: str


_ACTOR_ID_MAX = 64
_ACTOR_ID_BAD_CHAR = re.compile(r"[^A-Za-z0-9._-]")


def actor_id_for_session(session_id: str) -> str:
    """Deterministic, server-generated actor id for one OpenWorker conversation.

    Never derived from model output or accepted from the client — the integration
    plan's actor-isolation requirement depends on this being a value only OpenWorker's
    own session manager controls.

    Action Gateway requires ``^[A-Za-z0-9._-]{1,64}$`` — a `:` separator (the
    original, more readable choice here) is rejected outright, failing every
    session create with "actor_id must match ..." (owner-hit 2026-08-29). `-` is
    allowed and just as unambiguous a separator; the id is also sanitized and
    length-capped defensively, since nothing else in this codebase constrains
    `session_id`'s charset today.
    """
    raw = f"openworker-{session_id}"
    return _ACTOR_ID_BAD_CHAR.sub("-", raw)[:_ACTOR_ID_MAX]


def _create_sync(
    token: str,
    actor_id: str,
    *,
    tools: Optional[list[str]],
    toolbelt: Optional[str],
    default_policy: str,
    timeout: float,
):
    from pydo.action_gateway import ActionGatewayClient

    selected = list(tools or [])
    rules: list[dict] = []
    if toolbelt:
        ref = f"toolbelt:{toolbelt}"
        # Owner-hit 2026-08-30: a plain tool name in `tools=` works, a toolbelt
        # reference there does not (no error either — the session is created but
        # ends up with no usable tools). Every DigitalOcean-documented example that
        # actually uses a toolbelt puts the reference in a permissions RULE, never
        # in `tools=` alone — `SessionsOperations.create`'s docstring claims `tools=`
        # also accepts "version-pinned toolbelt references", but that isn't backed
        # by a single working example anywhere, so it's treated here as unconfirmed.
        # Send both: the rule form matches the confirmed-working shape; keeping the
        # entry in `tools=` too is harmless if unused and is kept in case that's
        # what actually scopes the session's tool catalog rather than the policy.
        selected.append(ref)
        rules.append({"tool": ref, "action": "allow"})
    client = ActionGatewayClient(token=token, timeout=int(timeout))
    return client.session.create(
        actor_id=actor_id,
        # "allow" here + OpenWorker's own PermissionEngine as the approval gate is
        # the integration plan's Option A — avoids a remote approval handshake
        # OpenWorker has no protocol to resolve yet (the plan's Option B, deferred).
        permissions={"default_action": default_policy, "rules": rules},
        # None ("all tools") when the user left both fields blank — the selection
        # then relies entirely on whatever the token's own Action Gateway access
        # already permits, per the integration plan's two-independent-filters note.
        tools=selected or None,
    )


async def create_session(
    token: str,
    actor_id: str,
    *,
    tools: Optional[list[str]] = None,
    toolbelt: Optional[str] = None,
    default_policy: str = "allow",
    timeout: float = 20.0,
) -> ActionGatewaySession:
    """Create an actor-scoped Action Gateway session and return its MCP endpoint."""
    try:
        session = await asyncio.to_thread(
            _create_sync,
            token,
            actor_id,
            tools=tools,
            toolbelt=toolbelt,
            default_policy=default_policy,
            timeout=timeout,
        )
    except ImportError as exc:
        raise ActionGatewayError(_INSTALL_HINT) from exc
    except Exception as exc:
        raise ActionGatewayError(f"Action Gateway session create failed: {exc}") from exc
    return ActionGatewaySession(session_id=session.id, mcp_url=session.url, actor_id=actor_id)


def _destroy_sync(token: str, session_id: str) -> None:
    from pydo.action_gateway import ActionGatewayClient

    client = ActionGatewayClient(token=token)
    client.sessions_api.delete(session_id)


async def destroy_session(token: str, session_id: str) -> None:
    """Best-effort session teardown — a slow or unreachable control plane must never
    block OpenWorker session cleanup, so failures are logged, not raised."""
    try:
        await asyncio.to_thread(_destroy_sync, token, session_id)
    except ImportError:
        pass  # nothing was ever created without the SDK either
    except Exception as exc:
        logger.warning("Action Gateway: failed to destroy session %s: %s", session_id, exc)
