"""DigitalOcean Action Gateway — control plane + tool-catalog translation.

**Control plane** (`create_session` / `destroy_session`): creates and destroys an
actor-scoped Action Gateway session and hands back its MCP endpoint, through the
real `pydo` SDK (`pydo.action_gateway`, `pip install pydo==0.39.0-beta.2` per
DigitalOcean's Managed Agents Design Partner Guide, Aug 2026) rather than a
hand-rolled REST call — `pydo` is an optional dependency
(`pip install 'openworker[action-gateway]'`), following the same pattern as the
`boto3`-optional Bedrock provider. `Session.url` is the SDK's own resolved MCP
endpoint, so this module never has to guess between the two endpoint shapes the
guide itself shows inconsistently (`/mcp/session/<id>` vs `/mcp/<id>`).

A pinned toolbelt reference is sent BOTH in the session's `tools=` selection and
as an explicit `permissions.rules` entry — every example DigitalOcean documents
using a toolbelt puts it in a rule; a plain individual tool name in `tools=` is
confirmed working, so this module no longer relies on `tools=` accepting a
toolbelt reference on its own.

**Tool-catalog translation** (`fetch_catalog` / `build_action_tool_callables`):
Action Gateway's actual MCP surface (`tools/list` at the session's own MCP URL)
ALWAYS returns exactly three meta-tools — `action_search`, `action_invoke`,
`action_code` — never the concrete tools a session was scoped to (confirmed
against a live account, 2026-08-30, across plain tools, a toolbelt, and no
selection at all). A concrete catalog with real names/descriptions/schemas is
only reachable through a separate REST endpoint (`GET /tools`, session/actor
identified by header, not through the MCP protocol at all), and a concrete tool
can only be CALLED by wrapping it in an `action_invoke` envelope — there is no
direct `tools/call` for e.g. `exa_web_search` itself. `build_action_tool_callables`
synthesizes one real OpenWorker tool per catalog entry so the model (and the
approval UI) sees `mcp__do-action-gateway__exa_web_search` the same way it would
see any other MCP-backed tool, with the `action_invoke` indirection hidden
entirely inside the callable.

This translation only runs when the connector has an explicit tool/toolbelt
selection — an unscoped session's catalog is 5000+ tools (a live account showed
6802), so `prepare_mcp_tools` (manager.py) falls back to the plain three
meta-tools when nothing is selected, matching the integration plan's "selected
tools should be the default" guidance rather than ever synthesizing all of it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

import httpx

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
ACTOR_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _sanitize_actor_id(value: str) -> str:
    return _ACTOR_ID_BAD_CHAR.sub("-", value)[:_ACTOR_ID_MAX]


def actor_id_for_session(session_id: str) -> str:
    """Deterministic, server-generated actor id for one OpenWorker conversation —
    the DEFAULT when the user hasn't configured a custom one (see `resolve_actor_id`).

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
    return _sanitize_actor_id(f"openworker-{session_id}")


def resolve_actor_id(session_id: str, custom_actor_id: Optional[str]) -> str:
    """The actor id to use for one OpenWorker conversation's Action Gateway session.

    A user-configured custom actor id (owner request 2026-08-31) takes priority —
    this is the intended way to make DigitalOcean-side Connections and Actor
    history (see the partner guide's "What are Actors?") persist across every
    OpenWorker conversation under one stable identity, rather than each new
    conversation getting a fresh, never-seen-before actor. Falls back to the
    per-conversation derived id when left blank. Sanitized defensively either
    way — the custom value is also format-validated at connect time
    (connectors/descriptors.py), but nothing stops the stored profile from
    being hand-edited afterward.
    """
    custom = (custom_actor_id or "").strip()
    if custom:
        return _sanitize_actor_id(custom)
    return actor_id_for_session(session_id)


def _split_csv(value: Any) -> list[str]:
    return [v.strip() for v in str(value or "").split(",") if v.strip()]


def parse_selection(profile: dict) -> tuple[list[str], list[str]]:
    """Parse the connector profile's "tools" and "toolbelt" fields — each a
    comma-separated list, so a user can configure several of either kind, e.g.
    tools=`exa_web_search, exa_web_fetch` alongside toolbelt=`jira-update@1,
    search_toolbelt@1` — into `(tools, toolbelts)`."""
    return _split_csv(profile.get("tools")), _split_csv(profile.get("toolbelt"))


def _normalize_toolbelt_ref(toolbelt: str) -> str:
    """A user pasting from an example (including this integration's own PR
    descriptions) very plausibly types the already-prefixed form
    ("toolbelt:my-belt@1") into a field documented as taking the bare name —
    strip a leading prefix defensively so it's never doubled into an invalid
    "toolbelt:toolbelt:my-belt@1" (owner-hit 2026-08-30, a real account:
    "toolbelt reference ... has an invalid name")."""
    return f"toolbelt:{toolbelt.removeprefix('toolbelt:')}"


def _create_sync(
    token: str,
    actor_id: str,
    *,
    tools: Optional[list[str]],
    toolbelts: Optional[list[str]],
    default_policy: str,
    timeout: float,
):
    from pydo.action_gateway import ActionGatewayClient

    selected = list(tools or [])
    rules: list[dict] = []
    for toolbelt in toolbelts or []:
        if not toolbelt:
            continue
        ref = _normalize_toolbelt_ref(toolbelt)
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
        # None ("all tools") when the user left every field blank — the selection
        # then relies entirely on whatever the token's own Action Gateway access
        # already permits, per the integration plan's two-independent-filters note.
        tools=selected or None,
    )


async def create_session(
    token: str,
    actor_id: str,
    *,
    tools: Optional[list[str]] = None,
    toolbelts: Optional[list[str]] = None,
    default_policy: str = "allow",
    timeout: float = 20.0,
) -> ActionGatewaySession:
    """Create an actor-scoped Action Gateway session and return its MCP endpoint.

    `tools` and `toolbelts` are each a LIST — every tool name and every
    version-pinned toolbelt reference the caller wants is included; there is
    no cap here of one toolbelt or one tool (owner-hit 2026-08-31: a user
    reasonably expects to combine several tools AND several toolbelts, e.g.
    `jira-update@1` alongside `search_toolbelt@1`, in one session)."""
    try:
        session = await asyncio.to_thread(
            _create_sync,
            token,
            actor_id,
            tools=tools,
            toolbelts=toolbelts,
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


def _bare_session_id(session_id: str) -> str:
    """Action Gateway session ids are urn-shaped (`do:managed_agents_session:<uuid>`);
    the REST catalog endpoint and the MCP transport's session header both want
    only the trailing uuid — matches the SDK's own `_external_session_id`."""
    return session_id.rsplit(":", 1)[-1]


async def fetch_catalog(
    token: str, session_id: str, actor_id: str, *, timeout: float = 20.0
) -> list[dict]:
    """The session's CONCRETE tool catalog — real name/description/inputSchema per
    tool, scoped to whatever the session was created with (toolbelt and/or plain
    tool names). See the module docstring for why this can't come from the MCP
    `tools/list` the session's own connection already has."""
    from pydo.gateway.transport import resolve_gateway_base_url

    base = resolve_gateway_base_url(None)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(
                f"{base}/tools",
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Session-Id": _bare_session_id(session_id),
                    "X-Actor-Id": actor_id,
                },
            )
    except ImportError as exc:
        raise ActionGatewayError(_INSTALL_HINT) from exc
    except httpx.HTTPError as exc:
        raise ActionGatewayError(f"could not reach Action Gateway: {exc}") from exc
    if resp.status_code >= 400:
        raise ActionGatewayError(
            f"Action Gateway tool catalog fetch failed ({resp.status_code}): "
            f"{resp.text[:300]}"
        )
    try:
        data = resp.json()
    except ValueError as exc:
        raise ActionGatewayError(
            f"Action Gateway returned a non-JSON tool catalog: {exc}"
        ) from exc
    return list(data.get("tools") or [])


CallAsync = Callable[[str, dict], Awaitable[Any]]


def _unwrap_invoke_result(raw: Any, real_name: str) -> Any:
    """`raw` is whatever `MCPManager.call(name, "action_invoke", ...)` returned.
    The outer MCP call almost always succeeds even when the underlying tool
    fails — that failure lives INSIDE the invoke envelope — and the MCP wrapper
    (`coworker/mcp/client.py::_result_payload`) hands back the envelope as a
    JSON-encoded TEXT string here, not a parsed dict (structuredContent is
    present too, but text takes priority whenever both are, which they always
    are for Action Gateway — confirmed against a live account). Unwrap it into
    the same `{"error": ...}` / direct-output shape every other OpenWorker
    tool already returns, so this is indistinguishable from a normal MCP tool
    to the engine and the approval/audit trail."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {
                "error": raw
                or f"Action Gateway invoke of {real_name!r} returned no results"
            }
    if not isinstance(raw, dict):
        return {
            "error": f"Action Gateway invoke of {real_name!r} returned an unexpected response"
        }
    if "error" in raw and "results" not in raw:
        return raw  # an outer MCP-level failure, already in the expected shape
    results = raw.get("results") or []
    if not results:
        return {"error": f"Action Gateway invoke of {real_name!r} returned no results"}
    result = (results[0] or {}).get("result") or {}
    status = result.get("status")
    if status and status != "succeeded":
        err = result.get("error") or {}
        message = err.get("message") if isinstance(err, dict) else str(err)
        return {"error": message or f"Action Gateway tool {real_name!r} failed"}
    return result.get("output")


def build_action_tool_callables(
    display_name: str,
    catalog: list[dict],
    call_async: CallAsync,
    loop: asyncio.AbstractEventLoop,
    *,
    timeout: float = 120.0,
) -> list[Callable[..., Any]]:
    """One real OpenWorker callable per catalog entry, each routing through the
    session's `action_invoke` meta-tool — the only way to actually call a
    concrete Action Gateway tool (see module docstring). Every synthesized tool
    stays fail-closed (`requires_approval=True`, unconditionally): each catalog
    entry's vendor-provided `annotations.readOnlyHint`/`destructiveHint` would be
    a principled basis for real per-tool risk classification, but wiring that
    into approval is deliberately deferred (Phase 2 of the integration plan) —
    this only builds the tool surface, it doesn't change the approval posture.
    """
    import aisuite as ai

    from ..mcp.tools import tool_name

    callables: list[Callable[..., Any]] = []
    for entry in catalog:
        real_name = entry.get("name")
        if not real_name:
            continue
        name = tool_name(display_name, real_name)
        description = (entry.get("description") or "")[:1024]

        def _invoke(_real_name: str = real_name, **kwargs: Any) -> Any:
            envelope = {
                "tools": [{"tool": _real_name, "arguments": kwargs}],
                "rationale": f"OpenWorker call to {_real_name}",
            }
            future = asyncio.run_coroutine_threadsafe(
                call_async("action_invoke", envelope), loop
            )
            return _unwrap_invoke_result(future.result(timeout), _real_name)

        _invoke.__name__ = name
        _invoke.__doc__ = description or f"Action Gateway tool {real_name}"
        _invoke.__aisuite_tool_metadata__ = ai.ToolMetadata(
            name=name,
            category="mcp",
            risk_level="medium",
            capabilities=[display_name],
            requires_approval=True,
        )
        _invoke.__coworker_schema__ = {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": entry.get("inputSchema")
                or {"type": "object", "properties": {}},
            },
        }
        callables.append(_invoke)
    return callables
