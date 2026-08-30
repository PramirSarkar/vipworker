"""DigitalOcean Action Gateway connector (Action_gateway_integration.md): a dynamic
MCP-backed connector whose vendor endpoint is a fresh, actor-scoped session minted
PER OpenWorker session_id, rather than one fixed `mcp_url` (jira/monday's shape).

Every case here mirrors the plan's Test Plan section, adapted to this codebase's
existing convention of stubbing the connection layer (no live DigitalOcean call —
see test_mcp_connectors.py's docstring): control-plane session creation is
monkeypatched exactly like `manager.mcp.ensure`/`manager.connect_mcp` already are
for jira/monday, so no live network is required.
"""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

from coworker.connectors.action_gateway import ActionGatewaySession, actor_id_for_session
from coworker.connectors.descriptors import get_descriptor
from coworker.connectors.setup import connector_list
from coworker.mcp.config import read_global
from coworker.secrets import SecretStore
from coworker.server.manager import SessionManager

NAME = "do-action-gateway"


def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("COWORKER_STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)


def _fake_tool(name):
    return SimpleNamespace(
        name=name, description=f"vendor {name}", inputSchema={"type": "object"}
    )


def _connect(manager, *, tools="", toolbelt="", actor_id=""):
    return manager.connect_connector(
        NAME,
        {"token": "dop_v1_test", "tools": tools, "toolbelt": toolbelt, "actor_id": actor_id},
    )


_ACTOR_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def test_actor_id_matches_the_real_action_gateway_constraint():
    """Regression (owner-hit 2026-08-29): the original `openworker:<session_id>`
    actor id used a `:` separator, which Action Gateway rejects outright —
    `session create response missing session object: {'code': 3, 'message':
    'actor_id must match ^[A-Za-z0-9._-]{1,64}$' ...}` — so every real session
    create silently failed and no tools ever surfaced, no matter how the
    connector was configured."""
    for session_id in ["0b15513e-bbf", "s1", "weird/chars:here spaces"]:
        actor_id = actor_id_for_session(session_id)
        assert _ACTOR_ID_RE.match(actor_id), actor_id
        assert len(actor_id) <= 64


def test_resolve_actor_id_prefers_a_custom_value(monkeypatch):
    """Owner request 2026-08-31: a user-configured Actor ID overrides the
    per-conversation derived one — the whole point being to reuse the same
    DigitalOcean-side actor (and its Connections) across every conversation.
    Blank/whitespace-only still falls back to the old per-session behavior."""
    from coworker.connectors.action_gateway import resolve_actor_id

    assert resolve_actor_id("s1", "my-app-user-123") == "my-app-user-123"
    assert resolve_actor_id("s1", "  my-app-user-123  ") == "my-app-user-123"
    assert resolve_actor_id("s1", None) == actor_id_for_session("s1")
    assert resolve_actor_id("s1", "") == actor_id_for_session("s1")
    assert resolve_actor_id("s1", "   ") == actor_id_for_session("s1")
    # Same custom actor id, two different conversations — no longer distinct,
    # which is the intended behavior here (unlike the auto-derived case).
    assert resolve_actor_id("s1", "shared") == resolve_actor_id("s2", "shared")
    # Sanitized defensively even though connect-time validation should already
    # reject anything invalid (see test_validate_rejects_a_malformed_actor_id).
    assert resolve_actor_id("s1", "weird id!") == "weird-id-"


def test_validate_rejects_a_malformed_actor_id(monkeypatch):
    import httpx

    from coworker.connectors.descriptors import get_descriptor

    d = get_descriptor(NAME)
    out = d.validate({"token": "dop_v1_x", "actor_id": "not valid!"})
    assert out.ok is False
    assert "Actor ID" in (out.error or "")

    # A well-formed actor id proceeds PAST the format check to the real
    # (mocked here) network call — never rejected as a format error itself.
    class FakeResponse:
        status_code = 200

        def json(self):
            return {"account": {"email": "a@b.com"}}

    monkeypatch.setattr(httpx, "get", lambda *a, **kw: FakeResponse())
    out2 = d.validate({"token": "dop_v1_x", "actor_id": "my-app-user-123"})
    assert out2.ok is True
    assert "Actor ID" not in (out2.error or "")


def test_parse_selection_splits_comma_separated_tools_and_toolbelts():
    from coworker.connectors.action_gateway import parse_selection

    tools, toolbelts = parse_selection(
        {"tools": " exa_web_search, exa_web_fetch ", "toolbelt": "jira-update@1,search_toolbelt@1"}
    )
    assert tools == ["exa_web_search", "exa_web_fetch"]
    assert toolbelts == ["jira-update@1", "search_toolbelt@1"]

    # Blank/missing fields parse to empty lists, never None or a crash.
    assert parse_selection({}) == ([], [])
    assert parse_selection({"tools": "", "toolbelt": "  "}) == ([], [])


def test_descriptor_is_dynamic_not_static_mcp_url():
    d = get_descriptor(NAME)
    assert d is not None
    assert d.mcp_dynamic is True
    assert d.mcp_url == ""  # no fixed vendor URL — one is minted per session
    assert {f.key for f in d.fields} == {"token", "actor_id", "tools", "toolbelt"}
    assert next(f for f in d.fields if f.key == "token").secret is True


def test_connect_seeds_placeholder_config_and_mcp_mode(tmp_path, monkeypatch):
    _state(tmp_path, monkeypatch)
    manager = SessionManager(data_dir=tmp_path / "data")
    monkeypatch.setattr(get_descriptor(NAME), "validate", lambda creds: SimpleNamespace(
        ok=True, identity=None, error=None
    ))

    out = _connect(manager, tools="exa_web_search, exa_web_fetch")
    assert out["ok"], out

    raw = read_global()[NAME]
    # Never a real URL until a session actually connects (see
    # _action_gateway_server_for) — this placeholder is never dialed.
    assert raw["requires_approval"] is False
    assert manager.secrets.get(f"{NAME}:default")["mode"] == "mcp"
    assert manager.secrets.get(f"{NAME}:default")["token"] == "dop_v1_test"

    row = {c["name"]: c for c in connector_list(manager.secrets)}[NAME]
    assert row["connected"] is True  # profile-based, not OAuth-tokens-based
    assert row["mcp"] is False  # no one-click OAuth button — manual fields only


def test_connector_backed_server_hidden_from_raw_mcp_tab(tmp_path, monkeypatch):
    _state(tmp_path, monkeypatch)
    manager = SessionManager(data_dir=tmp_path / "data")
    monkeypatch.setattr(get_descriptor(NAME), "validate", lambda creds: SimpleNamespace(
        ok=True, identity=None, error=None
    ))
    _connect(manager)
    assert NAME not in [s["name"] for s in manager.list_mcp()]


def test_prepare_mcp_tools_creates_one_session_per_conversation(tmp_path, monkeypatch):
    """Test Plan #1/#4/#5: tools surface once connected+effective, and two
    different OpenWorker sessions get two different actor-scoped Action Gateway
    sessions (never the same underlying MCP connection)."""
    _state(tmp_path, monkeypatch)
    manager = SessionManager(data_dir=tmp_path / "data")
    monkeypatch.setattr(get_descriptor(NAME), "validate", lambda creds: SimpleNamespace(
        ok=True, identity=None, error=None
    ))
    _connect(manager, tools="exa_web_search")
    monkeypatch.setattr(manager, "effective_connectors", lambda sid, agent=None: {NAME})

    created = []

    async def fake_create_session(token, actor_id, *, tools=None, toolbelts=None, default_policy="allow"):
        created.append({"token": token, "actor_id": actor_id, "tools": tools, "toolbelts": toolbelts})
        sid = f"sess-{len(created)}"
        return ActionGatewaySession(
            session_id=sid, mcp_url=f"https://actions.do-ai.run/mcp/session/{sid}", actor_id=actor_id
        )

    monkeypatch.setattr(
        "coworker.connectors.action_gateway.create_session", fake_create_session
    )

    async def fake_fetch_catalog(token, session_id, actor_id, **kw):
        # The real catalog endpoint — separate from tools/list — see
        # connectors/action_gateway.py's module docstring.
        return [
            {
                "name": "exa_web_search",
                "description": "Search the web with Exa.",
                "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
            }
        ]

    monkeypatch.setattr(
        "coworker.connectors.action_gateway.fetch_catalog", fake_fetch_catalog
    )

    ensured = []

    async def fake_ensure(server):
        ensured.append(server.name)
        # Real Action Gateway tools/list only ever returns the 3 meta-tools —
        # irrelevant here anyway since a catalog was fetched (see above), which
        # takes priority over conn.tools (build_action_tool_callables, not
        # build_callables).
        return SimpleNamespace(tools=[_fake_tool("action_search"), _fake_tool("action_invoke"), _fake_tool("action_code")])

    monkeypatch.setattr(manager.mcp, "ensure", fake_ensure)

    tools_a = asyncio.run(manager.prepare_mcp_tools("session-a"))
    tools_b = asyncio.run(manager.prepare_mcp_tools("session-b"))

    # Distinct actor ids, server-generated and deterministic from the session id —
    # never something the model could influence.
    assert created[0]["actor_id"] == actor_id_for_session("session-a")
    assert created[1]["actor_id"] == actor_id_for_session("session-b")
    assert created[0]["actor_id"] != created[1]["actor_id"]
    assert created[0]["tools"] == ["exa_web_search"]

    # Two distinct MCPManager connection keys — MCPManager caches by name, so this
    # is what makes actor isolation real instead of a shared/reused connection.
    assert ensured[0] != ensured[1]
    assert ensured[0].startswith(f"{NAME}:") and ensured[1].startswith(f"{NAME}:")

    # ...but the tool name the MODEL sees is stable across sessions — the session
    # id must never leak into model-visible context. Exactly one tool (from the
    # catalog, not the 3 meta-tools conn.tools returned above), fail-closed.
    assert len(tools_a) == len(tools_b) == 1
    name_a = tools_a[0].__aisuite_tool_metadata__.name
    name_b = tools_b[0].__aisuite_tool_metadata__.name
    assert name_a == name_b == "mcp__do-action-gateway__exa_web_search"
    assert tools_a[0].__aisuite_tool_metadata__.requires_approval is True


def test_custom_actor_id_is_shared_across_conversations(tmp_path, monkeypatch):
    """Owner request 2026-08-31: a configured Actor ID overrides the default
    per-conversation derivation — two DIFFERENT OpenWorker conversations both
    use the SAME DigitalOcean actor (so its Connections persist across chats),
    while still getting their own Action Gateway sessions and MCPManager
    connections (session != actor; sharing an actor across sessions is exactly
    what Action Gateway's own actor model supports)."""
    _state(tmp_path, monkeypatch)
    manager = SessionManager(data_dir=tmp_path / "data")
    monkeypatch.setattr(get_descriptor(NAME), "validate", lambda creds: SimpleNamespace(
        ok=True, identity=None, error=None
    ))
    _connect(manager, tools="exa_web_search", actor_id="my-app-user-123")
    monkeypatch.setattr(manager, "effective_connectors", lambda sid, agent=None: {NAME})

    created = []

    async def fake_create_session(token, actor_id, *, tools=None, toolbelts=None, default_policy="allow"):
        created.append(actor_id)
        sid = f"sess-{len(created)}"
        return ActionGatewaySession(
            session_id=sid, mcp_url=f"https://actions.do-ai.run/mcp/session/{sid}", actor_id=actor_id
        )

    async def fake_fetch_catalog(token, session_id, actor_id, **kw):
        return [{"name": "exa_web_search", "description": "", "inputSchema": {}}]

    monkeypatch.setattr(
        "coworker.connectors.action_gateway.create_session", fake_create_session
    )
    monkeypatch.setattr(
        "coworker.connectors.action_gateway.fetch_catalog", fake_fetch_catalog
    )

    ensured = []

    async def fake_ensure(server):
        ensured.append(server.name)
        return SimpleNamespace(tools=[])

    monkeypatch.setattr(manager.mcp, "ensure", fake_ensure)

    asyncio.run(manager.prepare_mcp_tools("session-x"))
    asyncio.run(manager.prepare_mcp_tools("session-y"))

    # Same actor both times — the configured value, not the per-session derivation.
    assert created == ["my-app-user-123", "my-app-user-123"]
    # ...but still two distinct MCPManager connections, one per conversation.
    assert ensured[0] != ensured[1]


def test_prepare_mcp_tools_reuses_the_cached_session(tmp_path, monkeypatch):
    """Test Plan #3 (toolbelt pin survives): re-preparing the SAME OpenWorker
    session must not mint a second Action Gateway session — one per conversation,
    not one per turn."""
    _state(tmp_path, monkeypatch)
    manager = SessionManager(data_dir=tmp_path / "data")
    monkeypatch.setattr(get_descriptor(NAME), "validate", lambda creds: SimpleNamespace(
        ok=True, identity=None, error=None
    ))
    _connect(manager, toolbelt="my-toolbelt@1")
    monkeypatch.setattr(manager, "effective_connectors", lambda sid, agent=None: {NAME})

    calls = []

    async def fake_create_session(token, actor_id, *, tools=None, toolbelts=None, default_policy="allow"):
        calls.append(toolbelts)
        return ActionGatewaySession(session_id="s1", mcp_url="https://x/mcp/session/s1", actor_id=actor_id)

    monkeypatch.setattr(
        "coworker.connectors.action_gateway.create_session", fake_create_session
    )
    monkeypatch.setattr(
        "coworker.connectors.action_gateway.fetch_catalog",
        lambda token, session_id, actor_id, **kw: asyncio.sleep(0, result=[]),
    )
    monkeypatch.setattr(
        manager.mcp, "ensure", lambda server: asyncio.sleep(0, result=SimpleNamespace(tools=[]))
    )

    asyncio.run(manager.prepare_mcp_tools("same-session"))
    # Nothing built an engine for "same-session", so a second prepare_mcp_tools
    # call runs the loop again — the cache that matters here is _mars_sessions
    # itself, kept on the manager across calls (not the engine-build short-circuit).
    asyncio.run(manager.prepare_mcp_tools("same-session"))

    assert calls == [["my-toolbelt@1"]]  # created once, reused the second time


def test_comma_separated_tools_and_toolbelts_all_reach_create_session(tmp_path, monkeypatch):
    """Regression (owner report 2026-08-31): the "Allowed tools" and "Toolbelt
    reference" fields must each accept a comma-separated LIST, not just one
    value — e.g. tools=`exa_web_search, exa_web_fetch` alongside
    toolbelt=`jira-update@1, search_toolbelt@1` in the same session."""
    _state(tmp_path, monkeypatch)
    manager = SessionManager(data_dir=tmp_path / "data")
    monkeypatch.setattr(get_descriptor(NAME), "validate", lambda creds: SimpleNamespace(
        ok=True, identity=None, error=None
    ))
    _connect(
        manager,
        tools="exa_web_search, exa_web_fetch",
        toolbelt="jira-update@1, search_toolbelt@1",
    )
    monkeypatch.setattr(manager, "effective_connectors", lambda sid, agent=None: {NAME})

    captured = {}

    async def fake_create_session(token, actor_id, *, tools=None, toolbelts=None, default_policy="allow"):
        captured["tools"] = tools
        captured["toolbelts"] = toolbelts
        return ActionGatewaySession(session_id="s1", mcp_url="https://x/mcp/session/s1", actor_id=actor_id)

    async def fake_fetch_catalog(token, session_id, actor_id, **kw):
        return []

    monkeypatch.setattr(
        "coworker.connectors.action_gateway.create_session", fake_create_session
    )
    monkeypatch.setattr(
        "coworker.connectors.action_gateway.fetch_catalog", fake_fetch_catalog
    )
    monkeypatch.setattr(
        manager.mcp, "ensure", lambda server: asyncio.sleep(0, result=SimpleNamespace(tools=[]))
    )

    asyncio.run(manager.prepare_mcp_tools("s1"))
    assert captured["tools"] == ["exa_web_search", "exa_web_fetch"]
    assert captured["toolbelts"] == ["jira-update@1", "search_toolbelt@1"]


def test_all_tools_fail_closed_pending_a_risk_catalog(tmp_path, monkeypatch):
    """Test Plan #8/#9: the plan requires the first release to fail closed and
    gate EVERY Action Gateway tool — read or destructive alike — until a
    tool-specific risk catalog exists (Phase 2, deliberately not implemented yet)."""
    _state(tmp_path, monkeypatch)
    manager = SessionManager(data_dir=tmp_path / "data")
    monkeypatch.setattr(get_descriptor(NAME), "validate", lambda creds: SimpleNamespace(
        ok=True, identity=None, error=None
    ))
    _connect(manager)
    monkeypatch.setattr(manager, "effective_connectors", lambda sid, agent=None: {NAME})
    monkeypatch.setattr(
        "coworker.connectors.action_gateway.create_session",
        lambda token, actor_id, **kw: asyncio.sleep(
            0, result=ActionGatewaySession(session_id="s1", mcp_url="https://x/mcp/session/s1", actor_id=actor_id)
        ),
    )

    async def fake_ensure(server):
        return SimpleNamespace(tools=[_fake_tool("exa_web_search"), _fake_tool("droplet_destroy")])

    monkeypatch.setattr(manager.mcp, "ensure", fake_ensure)

    tools = asyncio.run(manager.prepare_mcp_tools("s1"))
    assert len(tools) == 2
    assert all(t.__aisuite_tool_metadata__.requires_approval is True for t in tools)


def test_missing_connection_is_recorded_not_fatal(tmp_path, monkeypatch):
    """Test Plan #10: no token connected yet → the session runs without Action
    Gateway tools and the failure is recorded for the Connectors page, never
    raised out of prepare_mcp_tools."""
    _state(tmp_path, monkeypatch)
    manager = SessionManager(data_dir=tmp_path / "data")
    monkeypatch.setattr(get_descriptor(NAME), "validate", lambda creds: SimpleNamespace(
        ok=True, identity=None, error=None
    ))
    _connect(manager)
    manager.secrets.put(f"{NAME}:default", {})  # token removed out from under it
    monkeypatch.setattr(manager, "effective_connectors", lambda sid, agent=None: {NAME})

    assert asyncio.run(manager.prepare_mcp_tools("s1")) == []
    assert "not connected" in manager._mcp_errors[NAME]
    # Bookkeeping key is the STABLE connector name, never a session-scoped one —
    # otherwise every new conversation would grow this dict forever.
    assert NAME in manager._mcp_errors
    assert not any(k.startswith(f"{NAME}:") for k in manager._mcp_errors)


def test_disconnect_forgets_every_session_and_the_seeded_config(tmp_path, monkeypatch):
    """Test Plan #11/#15: disconnecting drops every live per-session connection,
    forgets every cached Action Gateway session, and removes the seeded global
    config — nothing lingers to be silently reused later."""
    _state(tmp_path, monkeypatch)
    manager = SessionManager(data_dir=tmp_path / "data")
    monkeypatch.setattr(get_descriptor(NAME), "validate", lambda creds: SimpleNamespace(
        ok=True, identity=None, error=None
    ))
    _connect(manager)
    manager._mars_sessions["s1"] = ActionGatewaySession(
        session_id="remote-1", mcp_url="https://x/mcp/session/remote-1", actor_id="openworker:s1"
    )
    manager.mcp._conns[f"{NAME}:s1"] = SimpleNamespace(shutdown=asyncio.Event())

    out = manager.disconnect_connector(NAME)
    assert out["ok"]
    assert manager._mars_sessions == {}
    assert manager.mcp._conns[f"{NAME}:s1"].shutdown.is_set()
    assert NAME not in read_global()
    assert manager.secrets.get(f"{NAME}:default") is None


def test_create_and_destroy_session_use_the_real_pydo_sdk(monkeypatch):
    """Unlike every other test in this file (which monkeypatches create_session
    itself, per this codebase's convention), this one exercises the real `pydo`
    SDK plumbing end to end — only the raw generated REST operation is stubbed —
    to prove create_session/destroy_session actually call it correctly, not just
    that this file's own mocks agree with themselves. Skips if the optional
    `pydo` dependency (`openworker[action-gateway]`) isn't installed."""
    import pytest

    pytest.importorskip("pydo")
    from pydo.operations._operations import SessionsOperations
    from coworker.connectors.action_gateway import create_session, destroy_session

    captured = {}

    def fake_create(self, *, body, **kwargs):
        captured["body"] = body
        return {
            "session": {"sessionUrn": "urn:ag:session:abc123", "name": body["name"]},
            "mcpUrl": "https://actions.do-ai.run/mcp/session/abc123",
        }

    def fake_delete(self, session_urn, **kwargs):
        captured["deleted"] = session_urn

    monkeypatch.setattr(SessionsOperations, "create", fake_create)
    monkeypatch.setattr(SessionsOperations, "delete", fake_delete)

    session = asyncio.run(
        create_session(
            "dop_v1_test", "openworker-s1", tools=["exa_web_search"], toolbelts=["belt@1"]
        )
    )
    assert session.session_id == "urn:ag:session:abc123"
    assert session.mcp_url == "https://actions.do-ai.run/mcp/session/abc123"
    assert session.actor_id == "openworker-s1"
    # The toolbelt ref lands in BOTH a permissions rule (the only shape ever shown
    # working in DigitalOcean's own docs) and the tools= selection (harmless if
    # unused there) — see the "owner-hit 2026-08-30" comment in action_gateway.py.
    assert captured["body"]["policy"] == {
        "defaultAction": "allow",
        "rules": [{"action": "allow", "tool": "toolbelt:belt@1"}],
    }
    assert set(captured["body"]["tools"]) == {"exa_web_search", "toolbelt:belt@1"}
    assert captured["body"]["actor_id"] == "openworker-s1"

    asyncio.run(destroy_session("dop_v1_test", session.session_id))
    assert captured["deleted"] == "urn:ag:session:abc123"


def test_toolbelt_only_still_produces_a_policy_rule(monkeypatch):
    """Regression (owner report 2026-08-30): "works with tool but not toolbelt" —
    a session created with ONLY a toolbelt reference (no plain tool names) must
    still carry an explicit permissions rule for it, not rely solely on `tools=`."""
    import pytest

    pytest.importorskip("pydo")
    from pydo.operations._operations import SessionsOperations
    from coworker.connectors.action_gateway import create_session

    captured = {}

    def fake_create(self, *, body, **kwargs):
        captured["body"] = body
        return {
            "session": {"sessionUrn": "urn:ag:session:xyz", "name": body["name"]},
            "mcpUrl": "https://actions.do-ai.run/mcp/session/xyz",
        }

    monkeypatch.setattr(SessionsOperations, "create", fake_create)

    asyncio.run(
        create_session("dop_v1_test", "openworker-s2", tools=None, toolbelts=["search_toolbelt@1"])
    )
    assert captured["body"]["policy"]["rules"] == [
        {"action": "allow", "tool": "toolbelt:search_toolbelt@1"}
    ]
    assert captured["body"]["tools"] == ["toolbelt:search_toolbelt@1"]


def test_multiple_tools_and_multiple_toolbelts_all_land_in_one_session(monkeypatch):
    """Regression (owner report 2026-08-31): configuring more than one toolbelt
    (e.g. jira-update@1 AND search_toolbelt@1) silently dropped everything past
    the first — toolbelt was a single str, not a list. Every tool and every
    toolbelt the user configures must all land in the same session."""
    import pytest

    pytest.importorskip("pydo")
    from pydo.operations._operations import SessionsOperations
    from coworker.connectors.action_gateway import create_session

    captured = {}

    def fake_create(self, *, body, **kwargs):
        captured["body"] = body
        return {
            "session": {"sessionUrn": "urn:ag:session:multi", "name": body["name"]},
            "mcpUrl": "https://actions.do-ai.run/mcp/session/multi",
        }

    monkeypatch.setattr(SessionsOperations, "create", fake_create)

    asyncio.run(
        create_session(
            "dop_v1_test",
            "openworker-s4",
            tools=["exa_web_search", "exa_web_fetch"],
            toolbelts=["jira-update@1", "search_toolbelt@1"],
        )
    )
    assert set(captured["body"]["tools"]) == {
        "exa_web_search",
        "exa_web_fetch",
        "toolbelt:jira-update@1",
        "toolbelt:search_toolbelt@1",
    }
    assert {r["tool"] for r in captured["body"]["policy"]["rules"]} == {
        "toolbelt:jira-update@1",
        "toolbelt:search_toolbelt@1",
    }


def test_toolbelt_field_already_containing_the_prefix_is_not_doubled(monkeypatch):
    """Regression (owner-hit 2026-08-30, a real account): a user pasting the
    fully-prefixed form ("toolbelt:jira-update@1") into the "Toolbelt reference"
    field — every example they'd ever seen, including this integration's own
    fields help text elsewhere, shows that form — must not produce
    "toolbelt:toolbelt:jira-update@1", which the real API rejects outright
    ("toolbelt reference ... has an invalid name")."""
    import pytest

    pytest.importorskip("pydo")
    from pydo.operations._operations import SessionsOperations
    from coworker.connectors.action_gateway import create_session

    captured = {}

    def fake_create(self, *, body, **kwargs):
        captured["body"] = body
        return {
            "session": {"sessionUrn": "urn:ag:session:xyz2", "name": body["name"]},
            "mcpUrl": "https://actions.do-ai.run/mcp/session/xyz2",
        }

    monkeypatch.setattr(SessionsOperations, "create", fake_create)

    asyncio.run(
        create_session(
            "dop_v1_test", "openworker-s3", toolbelts=["toolbelt:jira-update@1"]
        )
    )
    assert captured["body"]["tools"] == ["toolbelt:jira-update@1"]
    assert captured["body"]["policy"]["rules"] == [
        {"action": "allow", "tool": "toolbelt:jira-update@1"}
    ]


def test_delete_session_tears_down_its_action_gateway_session(tmp_path, monkeypatch):
    """Test Plan #15: deleting one OpenWorker conversation destroys only ITS
    Action Gateway session, not every session for the connector."""
    _state(tmp_path, monkeypatch)
    manager = SessionManager(data_dir=tmp_path / "data")
    manager._loop = None  # no running loop in this sync test → synchronous fallback path
    manager._mars_sessions["s1"] = ActionGatewaySession(
        session_id="remote-1", mcp_url="https://x/mcp/session/remote-1", actor_id="openworker:s1"
    )
    manager._mars_sessions["s2"] = ActionGatewaySession(
        session_id="remote-2", mcp_url="https://x/mcp/session/remote-2", actor_id="openworker:s2"
    )

    manager.delete_session("s1")
    assert "s1" not in manager._mars_sessions
    assert "s2" in manager._mars_sessions


# -- tool-catalog translation (owner request 2026-08-30) -----------------------
# Action Gateway's actual MCP tools/list ALWAYS returns just action_search /
# action_invoke / action_code, never a concrete tool like exa_web_search directly
# (confirmed against a live account across plain tools, a toolbelt, and no
# selection at all) — build_action_tool_callables translates a REAL catalog
# (fetched separately, see fetch_catalog) into real per-tool OpenWorker
# callables that hide the action_invoke indirection.


async def test_build_action_tool_callables_produces_real_named_tools():
    """Async test (pytest-asyncio, asyncio_mode=auto): the synthesized callable
    bridges back to THIS running loop via run_coroutine_threadsafe, exactly like
    build_callables' own _invoke (see test_mcp.py's test_bridge_invokes_session_on_loop)
    — it must be invoked from a different thread (asyncio.to_thread), never
    called directly on the loop that's meant to service it, or the blocking
    `.result()` deadlocks against the very loop it's waiting on."""
    from coworker.connectors.action_gateway import build_action_tool_callables

    catalog = [
        {
            "name": "exa_web_search",
            "description": "Search the web with Exa.",
            "inputSchema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
        {"name": "exa_web_fetch", "description": "Fetch a URL.", "inputSchema": {}},
        {"description": "no name — must be skipped"},
    ]
    calls = []

    async def call_async(tool, args):
        calls.append((tool, args))
        return '{"total_count":1,"success_count":1,"error_count":0,"results":[{"index":0,"tool":"exa_web_search","result":{"status":"succeeded","output":{"hits":3}}}]}'

    loop = asyncio.get_running_loop()
    fns = build_action_tool_callables(NAME, catalog, call_async, loop)
    assert {fn.__name__ for fn in fns} == {
        "mcp__do-action-gateway__exa_web_search",
        "mcp__do-action-gateway__exa_web_fetch",
    }
    search = next(f for f in fns if "exa_web_search" in f.__name__)
    assert search.__aisuite_tool_metadata__.requires_approval is True
    assert search.__coworker_schema__["function"]["parameters"]["required"] == ["query"]

    result = await asyncio.to_thread(search, query="DigitalOcean")
    assert result == {"hits": 3}
    # The real tool name is baked into the action_invoke envelope, never
    # exposed as its own MCP tool name — this is the entire indirection
    # the translation layer exists to hide from the model.
    tool_called, envelope = calls[0]
    assert tool_called == "action_invoke"
    assert envelope["tools"] == [{"tool": "exa_web_search", "arguments": {"query": "DigitalOcean"}}]


def test_unwrap_invoke_result_surfaces_a_per_tool_failure():
    from coworker.connectors.action_gateway import _unwrap_invoke_result

    # The exact failure shape confirmed against a live account (unknown tool).
    envelope = (
        '{"total_count":1,"success_count":0,"error_count":1,"results":['
        '{"index":0,"tool":"nonexistent_tool_xyz","result":{"status":"failed",'
        '"error":{"class":"not_found","message":"Requested tool was not found. '
        'Verify the tool name and retry.","retriable":false}}}]}'
    )
    out = _unwrap_invoke_result(envelope, "nonexistent_tool_xyz")
    assert out == {"error": "Requested tool was not found. Verify the tool name and retry."}

    # A dict (structuredContent) is accepted just as well as the text-string form.
    out2 = _unwrap_invoke_result(
        {"results": [{"result": {"status": "succeeded", "output": "ok"}}]}, "x"
    )
    assert out2 == "ok"

    # No results at all → a clear error, never a silent None.
    assert _unwrap_invoke_result({"results": []}, "x") == {
        "error": "Action Gateway invoke of 'x' returned no results"
    }


def test_fetch_catalog_hits_the_rest_endpoint_not_mcp(monkeypatch):
    """Regression: the catalog can ONLY come from GET /tools with session/actor
    identified by header — never from the session's MCP connection, which
    always returns the 3 meta-tools regardless of scoping."""
    import httpx

    from coworker.connectors.action_gateway import fetch_catalog

    captured = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"tools": [{"name": "exa_web_search"}]}

    class FakeAsyncClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, *, headers):
            captured["url"] = url
            captured["headers"] = headers
            return FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    out = asyncio.run(
        fetch_catalog("dop_v1_x", "do:managed_agents_session:abc-123", "openworker-s1")
    )
    assert out == [{"name": "exa_web_search"}]
    assert captured["url"].endswith("/tools")
    assert captured["headers"]["X-Session-Id"] == "abc-123"  # urn prefix stripped
    assert captured["headers"]["X-Actor-Id"] == "openworker-s1"
    assert captured["headers"]["Authorization"] == "Bearer dop_v1_x"
