I’ll trace MARS’s Action gateway contract locally, then compare it with openworker’s execution and tool-routing model from the upstream repository. I’ll keep this read-only and produce an integration report with architecture mapping, protocol details, security boundaries, and a staged implementation plan.



Searched for regex `Action gateway|action gateway|gateway|actions` (`mars`), 166 results

Searched for regex `action gateway|gateway|tool|MCP|connector` (`vipworker` · `coworker/**`), 306 results

Fetched 2 resources

The local evidence points to two MARS integration modes: Open Harness exposes `do.actions` declaratively, while the direct SDK/MCP path creates an actor-scoped Action Gateway session and hands its MCP endpoint to an agent. OpenWorker already has a Python engine, connector/tool registry, MCP support, approval gates, and audit provenance, so the key question is where an external MCP tool catalog should enter that pipeline without bypassing OpenWorker’s governance.

Searched for regex `MCP|mcp|ToolRegistry|approval|risk` (`vipworker` · `coworker/{tools,connectors,providers,config.py,secrets.py,permissions.py,provenance.py,agent.py}/**`), 333 results

Read 

Read 

Read , lines 760 to 850

Read , lines 1 to 180

Read , lines 1 to 260

The control-plane mismatch is now clear: MARS sessions can enforce `default_policy` and tool selection at the gateway, but OpenWorker’s engine independently decides approval from local tool metadata and records provenance. I’m checking the concrete MCP client and registry interfaces now, because that determines whether integration should be a native connector, a generic MCP server entry, or an adapter that wraps MARS’s SDK.

Read 

Read 

Read 

Read 

Read , lines 240 to 360

Read , lines 250 to 470



Read , lines 1 to 100

Read , lines 360 to 500

Fetched 3 resources

Read 

Read , lines 180 to 245

Read , lines 1 to 150



Searched for regex `MCPManager|build_callables|load_mcp_servers|extra_tools|mcp_tools` (`vipworker` · `coworker/**`), 35 results

Read 

Fetched 2 resources

Read 

Read , lines 25 to 40

Read , lines 1 to 80

Read , lines 1170 to 1335

Read , lines 640 to 690

Read , lines 2370 to 2420

Read , lines 1 to 120

Read 

OpenWorker’s existing MCP path is a strong fit for the direct MARS route: it supports streamable HTTP, bearer headers, tool allow/deny filtering, lazy persistent connections, schema-preserving wrappers, and per-tool approval metadata. One important design constraint is that OpenWorker currently prepares MCP tools before engine creation and treats a server as a named shared connection, whereas MARS’s security model is actor/session scoped; I’m validating lifecycle and test coverage before I turn that into recommendations.

No matches found. Your search pattern might be excluded completely by either the search.exclude settings or .*ignore files.
If you believe that it should have results, you can check into the .*ignore files and the exclude setting (here are some excluded patterns for reference:[**/node_modules,**/bower_components,**/*.code-search]).
Then if you want to include those files you can call the tool again by setting "includeIgnoredFiles" to true.

Searched for regex `prepare_mcp_tools|MCPManager|build_callables|mcp__` (`vipworker` · `tests/**`), 75 results

Read , lines 220 to 270

Read , lines 1390 to 1565

Read , lines 1 to 150

Read , lines 100 to 130

# MARS Action Gateway and OpenWorker Integration Report

## Executive Summary

The cleanest integration is to connect MARS Action Gateway to OpenWorker as a per-session remote MCP server.

MARS already exposes Action Gateway sessions through MCP endpoints. OpenWorker already has:

- A streamable HTTP MCP client
- MCP tool discovery and schema conversion
- Per-server tool filtering
- Secret-backed HTTP headers
- Lazy, persistent MCP connections
- Approval gating
- Audit/provenance recording
- Workspace and persona-level MCP scoping

Therefore, the first implementation should not embed the MARS Python SDK into OpenWorker’s agent loop. It should create a MARS Action Gateway session, connect OpenWorker to that session’s MCP URL, and expose the resulting tools through OpenWorker’s existing `ToolRegistry`.

The main architectural issue is lifecycle: MARS Action Gateway sessions are actor- and session-scoped, while OpenWorker’s current MCP manager caches connections by server name. A MARS integration must ensure that every OpenWorker conversation receives its own correctly scoped MARS session and MCP connection.

## Relevant MARS Functionality

MARS exposes two Action Gateway modes.

### 1. Managed Open Harness mode

Open Harness accepts declarative tool configuration such as:

```yaml
tools:
  - do.actions
```

or:

```yaml
tools:
  - do.actions:
      - exa_web_search
      - exa_web_fetch
```

This mode lets MARS manage:

- Actors
- Action Gateway sessions
- Tool selection
- Toolbelt versioning
- Permission policy
- MCP wiring
- Credential isolation

The relevant behavior is documented in `T20-action-gateway-open-harness.md`.

### 2. Direct SDK/MCP mode

The direct mode creates a session through the DigitalOcean SDK:

```python
from pydo.action_gateway import ActionGatewayClient

ag = ActionGatewayClient(
    token=os.environ["DIGITALOCEAN_TOKEN"]
)

session = ag.session.create(
    actor_id="user_123",
    permissions={
        "default_policy": "ask",
        "rules": [
            {
                "tool": "toolbelt:search_toolbelt@1",
                "action": "allow",
            }
        ],
    },
)
```

The session supplies tools to an inference client:

```python
response = client.chat.completions.create(
    model="deepseek-v4-pro",
    messages=messages,
    tools=session.tools(),
)
```

Alternatively, the session can be exposed through MCP:

```text
https://actions.do-ai.run/mcp/session/<SESSION_ID>
```

The direct integration contract is described in `T21-action-gateway-direct.md`.

### MARS security model

The important MARS security properties are:

- Actor isolation
- Connections associated with actors
- Reuse of connections for the same actor
- Session-level permissions
- Toolbelt version pinning
- Runtime authorization when a connection is missing
- Credentials hidden from the model
- Action Gateway tool-call tracing

The actor isolation test in `T21-action-gateway-direct.md` is especially important. A connection created for one actor must not be usable by another actor.

## Relevant OpenWorker Functionality

OpenWorker’s MCP implementation is already structurally compatible.

### MCP configuration

MCP configuration supports:

- HTTP and streamable HTTP transports
- Custom headers
- Secret interpolation
- Tool inclusion and exclusion lists
- Server-level approval configuration
- Global and trusted-workspace configuration

A conceptual MARS entry would look like:

```json
{
  "mcpServers": {
    "mars-actions": {
      "type": "streamable-http",
      "url": "https://actions.do-ai.run/mcp/session/<SESSION_ID>",
      "headers": {
        "Authorization": "Bearer ${DIGITALOCEAN_TOKEN}"
      },
      "include_tools": [
        "exa_web_search",
        "exa_web_fetch"
      ],
      "requires_approval": true
    }
  }
}
```

The token should not be written directly into this file. It should be resolved through OpenWorker’s `SecretStore`.

### MCP connection management

MCPManager currently:

1. Opens a streamable HTTP MCP connection.
2. Initializes the MCP client session.
3. Lists tools.
4. Keeps the connection alive.
5. Calls remote tools asynchronously.
6. Closes the connection when the manager shuts down.

This is a good fit for MARS’s MCP endpoint.

### Tool registration

MCP tool wrapping converts every remote MCP tool into an OpenWorker registry callable.

It preserves:

- Remote tool name
- Description
- Input schema
- Server identity
- Approval metadata

Tools receive names such as:

```text
mcp__mars_actions__exa_web_search
```

The generated callable bridges synchronous registry execution back to the asynchronous MCP connection.

### Agent integration

OpenWorker builds a `ToolRegistry` and accepts extra tools during engine construction in `agent.py`.

The server prepares MCP tools before constructing the engine:

```text
prepare_mcp_tools(...)
    -> build_callables(...)
    -> get_engine(extra_tools=...)
    -> TurnEngine
```

This is visible in server/app.py and server/manager.py.

### Approval and audit behavior

OpenWorker’s permission engine classifies tools by risk and applies:

- Interactive approval
- Auto-approval rules
- Read-only restrictions
- Session grants
- Task-scoped standing rules
- Hard safety floors
- Audit provenance

The engine records approval origins and tool-call outcomes. This means Action Gateway calls can appear as normal OpenWorker tool calls, provided their metadata is correctly classified.

## Recommended Integration Architecture

```mermaid
flowchart TD
    UI[OpenWorker UI] --> OW[OpenWorker session manager]
    OW --> AGCreate[Create MARS Action Gateway session]
    AGCreate --> AG[DigitalOcean Action Gateway]
    AG --> MCPURL[Per-session MCP endpoint]
    OW --> MCP[MCPManager]
    MCP --> MCPURL
    MCP --> Discover[tools/list]
    Discover --> Registry[OpenWorker ToolRegistry]
    Registry --> Policy[OpenWorker PermissionEngine]
    Policy --> Engine[TurnEngine]
    Engine --> Model[Configured LLM]
    Engine --> Registry
    Registry --> MCPCall[tools/call]
    MCPCall --> AG
    AG --> Provider[Connected provider/action]
```

### Session creation flow

For each OpenWorker conversation:

1. Resolve the authenticated OpenWorker user identity.
2. Derive a stable MARS `actor_id`.
3. Create a MARS Action Gateway session for that actor.
4. Apply the selected toolbelt or explicit tool list.
5. Configure the MARS session policy.
6. Build a session-specific MCP server definition.
7. Connect through OpenWorker’s `MCPManager`.
8. Discover and filter tools.
9. Register tools in the OpenWorker `ToolRegistry`.
10. Run the agent normally.
11. Destroy or close the MARS session when the OpenWorker session is destroyed.

The MARS session identifier must not be exposed to the model unless there is a strong operational reason. It belongs in runtime metadata, not the prompt.

## Recommended Permission Ownership

There are two possible approval owners.

### Option A: OpenWorker owns approvals

Recommended for initial integration.

MARS should use a permissive execution policy for the selected tools, while OpenWorker applies its own approval gate:

```text
MARS:
  default_policy: allow

OpenWorker:
  requires_approval: true
  PermissionEngine decides whether the tool call runs
```

Advantages:

- One visible approval prompt
- OpenWorker’s existing approval UI remains authoritative
- OpenWorker audit records contain the user decision
- No remote approval handshake is required
- Avoids MCP clients hanging on an approval that they cannot answer

This aligns with the MARS test note in `T21-action-gateway-direct.md`, which warns that an `ask` policy may not be usable through a normal MCP client.

### Option B: MARS owns approvals

Not recommended for the first integration.

MARS would use:

```text
default_policy: ask
```

OpenWorker would call the MCP tool and wait for MARS to produce or resolve an approval.

Problems:

- The current OpenWorker MCP client has no MARS-specific approval-resolution protocol.
- The MCP call may block or fail if MARS expects an external approval consumer.
- The user could see no OpenWorker approval card while the call is waiting remotely.
- Audit provenance would be split across two systems.
- Retry and cancellation semantics become difficult.

This model would require an explicit bridge for MARS approval events, probably through the Action Gateway SDK or a MARS control API. It should be treated as a later phase.

## Tool Selection Strategy

MARS supports both all-tools and selected-tools forms.

For OpenWorker, selected tools should be the default:

```text
Allowed:
  exa_web_search
  exa_web_fetch
  digitalocean-specific tools required by the persona

Unavailable:
  execute_code
  arbitrary infrastructure mutation
  unrelated integrations
```

There should be two independent filters:

1. MARS-side tool selection or toolbelt pinning
2. OpenWorker-side `include_tools` filtering

The OpenWorker filter should never be treated as the only security boundary. MARS must also receive the intended selection, because a server-side catalog expansion must not automatically expand an existing OpenWorker session.

Toolbelt references should be version-pinned:

```text
toolbelt:my-toolbelt@1
```

When version `@2` is created, an existing OpenWorker session should remain on `@1`.

The relevant MARS requirements are captured in `T20-action-gateway-open-harness.md`.

## Critical Lifecycle Issue

OpenWorker’s current MCP manager caches connections by:

```text
server.name
```

That is safe for ordinary static MCP servers. It is potentially unsafe for MARS sessions.

For example, this configuration is dangerous if reused globally:

```text
mars-actions -> https://actions.do-ai.run/mcp/session/SESSION_A
```

A second OpenWorker conversation might reuse the connection to `SESSION_A`, causing:

- Tool access from the wrong MARS session
- Wrong actor credentials
- Incorrect MARS policy
- Cross-conversation data leakage
- Incorrect Action Gateway tracing

The integration must use one of these designs:

### Preferred: session-scoped server identity

Use a unique internal MCP server name for every OpenWorker session:

```text
mars-actions-<openworker-session-id>
```

The manager then caches the MARS connection separately for each OpenWorker session.

### Alternative: session-scoped MCP manager

Give each OpenWorker session its own MCP manager or connection namespace. This is cleaner conceptually but has a larger lifecycle impact.

### Avoid: mutable shared server URL

Do not reuse one server name while changing its URL between conversations. That risks stale cached connections and race conditions.

## Actor Identity Mapping

MARS actors are a multi-tenant boundary. OpenWorker needs a deterministic mapping such as:

```text
actor_id = "openworker:" + authenticated_user_id
```

For local-only OpenWorker deployments, the identity could be based on a stable local installation identifier, but it must not be regenerated for every message.

The mapping should not use:

- A random ID per turn
- A workspace path alone
- An untrusted model-provided value
- A raw email address without normalization and policy

The actor ID should be created by the server-side session manager, never by the model.

## Credential Handling

The DigitalOcean token must remain outside:

- Model messages
- Tool descriptions
- Tool arguments
- Tool results
- Approval card text
- Persisted conversation history

OpenWorker already has a suitable secret path through `SecretStore`.

The preferred configuration is:

```json
{
  "headers": {
    "Authorization": "Bearer ${DIGITALOCEAN_TOKEN}"
  }
}
```

The runtime should resolve the token only when creating the HTTP transport.

Do not use:

```json
{
  "headers": {
    "Authorization": "Bearer dop_v1_actual_token"
  }
}
```

The integration should also redact authorization headers from:

- MCP configuration responses
- Debug logs
- Connection errors
- Audit records
- UI status payloads

## Risk Classification

Generic MCP tools currently default to a medium-risk, approval-required metadata profile in mcp/tools.py.

That default is appropriate for MARS tools, but the integration should not classify every remote tool identically forever.

A better long-term mapping is:

| MARS tool type | OpenWorker risk |
|---|---|
| Read-only search/fetch | Egress or read, depending on payload behavior |
| Cloud inventory query | Egress/read |
| Create or update cloud resource | External |
| Delete or destroy resource | External, human-only |
| Execute arbitrary code | Exec or external, human-only |
| Send message/email | External |
| Credential or connection management | Human-only |

The first release should fail closed and mark all MARS tools as approval-required. Tool-specific risk classification can be added after the Action Gateway catalog is known and tested.

Do not blindly honor a remote `requires_approval: false` setting by turning all tools into local reads. A MARS tool may have significant external side effects even though it is technically an MCP call.

## MCP Endpoint Compatibility

MARS’s documentation currently shows inconsistent endpoint shapes:

```text
https://actions.do-ai.run/mcp/session/<SESSION_ID>
```

and:

```text
https://actions.do-ai.run/mcp/<SESSION_ID>
```

This discrepancy is noted in `T21-action-gateway-direct.md`.

Before implementation, verify which endpoint is currently supported. OpenWorker’s streamable HTTP client expects the actual MCP transport endpoint, so the URL must be confirmed with a real `initialize` and `tools/list` exchange.

The integration should not hard-code both forms or silently fall back between them without clear error reporting.

## OpenWorker UI and Configuration Proposal

The user-facing configuration should likely be an OpenWorker connector entry rather than requiring manual editing of `mcp.json`.

Possible flow:

1. User selects “DigitalOcean Action Gateway”.
2. User supplies or selects a DigitalOcean credential.
3. User selects an actor identity or uses the current OpenWorker identity.
4. User selects:
   - All Action Gateway tools
   - A toolbelt
   - An explicit tool list
5. OpenWorker creates a MARS session.
6. OpenWorker tests the MCP endpoint.
7. The UI displays the discovered tool count.
8. The tools become available only to the selected persona/session.

The existing MCP connector lifecycle in server/manager.py already provides useful patterns for:

- Connect
- Verify
- List tools
- Report connection errors
- Remove a server
- Clear stored credentials
- Avoid interactive authentication during ordinary turns

The MARS connector should follow those patterns but use a session-specific endpoint rather than a single permanent server URL.

## Error Handling Requirements

The integration should explicitly handle:

### Session creation failure

The OpenWorker session should remain usable without MARS tools and show a concise connection notice.

### MCP initialization failure

Show the MARS connection as unavailable and preserve the underlying error for diagnostics.

### Missing provider connection

MARS may initiate an authorization flow at runtime. OpenWorker must not open a browser unexpectedly during an agent turn. The user should be directed to an explicit connection action.

### MARS policy denial

Return a structured tool error to the model and record the denial in OpenWorker audit data.

### Remote tool timeout

Use a bounded timeout. The current MCP wrapper uses a 120-second default. MARS actions may need a configurable timeout for longer infrastructure operations.

### Session expiration

Detect expired or destroyed MARS sessions, invalidate the local connection, and surface a reconnect action.

### OpenWorker cancellation

When the user stops a turn, OpenWorker should cancel the pending MCP call where possible. The MARS session should not be destroyed merely because one tool call was cancelled unless the API requires it.

## Audit and Observability

MARS provides Action Gateway insights with tool-call latency, status, and errors. OpenWorker separately records tool-call events and approval provenance.

The integration should preserve correlation fields:

```text
openworker_session_id
mars_actor_id
mars_action_session_id
tool_name
tool_call_id
approval_origin
timestamp
latency
status
```

The MARS session ID should be stored as internal metadata, not injected into model context.

A successful call should be traceable in both systems:

```text
OpenWorker audit:
  mcp__mars_actions__exa_web_search
  approved by user
  completed

MARS Insights:
  exa_web_search
  session <id>
  status success
  latency <n>
```

This dual traceability is especially important when diagnosing:

- Wrong actor usage
- Duplicate actions
- Remote errors
- Approval mismatches
- Session reuse bugs

The MARS monitoring requirements are described in `T23-monitoring-and-insights.yaml`.

## SDK Adapter Versus MCP Adapter

### MCP adapter

Recommended first.

Advantages:

- Reuses OpenWorker’s existing MCP implementation
- No new model/provider abstraction
- Works with any OpenWorker-supported model
- Preserves standard tool schemas
- Keeps MARS-specific logic in connection/session setup
- Easier to test and remove

### Python SDK adapter

Useful later for lifecycle management.

The SDK adapter could handle:

- MARS actor creation
- Action Gateway session creation
- Toolbelt management
- Session policy
- Connection reuse
- Session destruction
- Approval event integration

However, it should not directly execute tools alongside OpenWorker’s MCP path. Having both SDK and MCP execution paths would create inconsistent:

- Tool names
- Approval behavior
- Retry semantics
- Audit records
- Error formats

The best division is:

```text
MARS SDK:
  control plane
  actor/session/toolbelt creation
  policy setup
  lifecycle

MCP:
  data plane
  tools/list
  tools/call
```

## Suggested Implementation Phases

### Phase 0: Compatibility spike

Read-only validation, with no production integration:

1. Create a MARS Action Gateway session.
2. Construct a streamable HTTP MCP definition.
3. Connect using OpenWorker’s existing `MCPManager`.
4. Run `initialize`.
5. Run `tools/list`.
6. Call `exa_web_search`.
7. Confirm credentials do not appear in messages or results.
8. Confirm the connection is isolated from another OpenWorker session.

### Phase 1: Session-scoped MARS MCP connector

Implement:

- MARS session creation
- Stable actor mapping
- Session-specific MCP server names
- Selected tool/toolbelt support
- Secret-backed bearer authentication
- Cleanup on OpenWorker session destruction
- Connection status reporting

Keep OpenWorker as the approval owner.

### Phase 2: Tool risk catalog

Add known MARS tool classifications:

- Read
- Egress
- External side effect
- Exec
- Human-only

Add tests for dangerous infrastructure operations and credential-related tools.

### Phase 3: UI integration

Add connector setup and session status:

- Connect
- Test
- Disconnect
- Tool selection
- Toolbelt selection
- Current actor
- Current MARS session status

### Phase 4: MARS approval bridge

Only if MARS requires remote approval for selected deployments:

- Subscribe to MARS approval events
- Convert remote approval requests into OpenWorker inbox items
- Resume the MCP call after approval
- Correlate both audit trails
- Handle cancellation and timeout explicitly

## Test Plan

The initial implementation should cover these cases:

1. One OpenWorker session can list MARS tools.
2. A selected tool list excludes unselected tools.
3. A pinned toolbelt remains unchanged after a newer version is created.
4. Two OpenWorker sessions use different MARS sessions.
5. Two actors cannot access each other’s MARS connections.
6. The DigitalOcean token never appears in model context.
7. The token never appears in tool results or approval cards.
8. A read-only MARS call reaches the expected OpenWorker approval behavior.
9. A destructive MARS call cannot bypass OpenWorker approval.
10. A missing MARS connection produces a visible reconnect path.
11. A destroyed MARS session is not reused from OpenWorker’s MCP cache.
12. A remote tool error is returned as a structured tool failure.
13. Cancellation does not leave orphaned tool calls.
14. MARS and OpenWorker audit records can be correlated.
15. Session cleanup closes the MCP connection and destroys or expires the MARS session as intended.

OpenWorker already has MCP tests in `test_mcp.py` and connector approval tests in `test_approval_integrity.py`. Those should be extended rather than creating a parallel test framework.

## Main Risks

### Critical: Cross-session connection reuse

The current server-name cache can accidentally reuse one MARS session for another OpenWorker session. This must be addressed before production use.

### Critical: Cross-actor credential access

The actor ID must be server-generated and stable. Never accept it from model output or untrusted workspace configuration.

### High: Double approval systems

Using both MARS `ask` and OpenWorker approval without a defined bridge can cause hangs, duplicate prompts, or unresolvable calls.

### High: Over-broad tool exposure

Using `do.actions` or an all-tools Action Gateway session by default could expose infrastructure mutation and code execution capabilities unnecessarily.

### Medium: Endpoint drift

The MARS documentation currently contains inconsistent MCP endpoint paths. Endpoint discovery must be confirmed against the live service.

### Medium: Catalog risk ambiguity

A generic MCP `requires_approval` flag is not enough to determine whether a cloud action is safe. MARS tools need explicit risk classification.

## Final Recommendation

Proceed with a session-scoped MCP integration:

```text
OpenWorker session
  -> create MARS actor-scoped Action Gateway session
  -> configure selected/pinned tools
  -> connect to that session’s MCP endpoint
  -> register tools in ToolRegistry
  -> let OpenWorker PermissionEngine own approvals
  -> record OpenWorker and MARS correlation metadata
```

Do not make code changes yet. Before implementation, perform the Phase 0 compatibility spike to confirm:

- The current MARS MCP endpoint
- The current SDK/API versions
- Whether MARS `default_policy: allow` works correctly for MCP clients
- How Action Gateway session cleanup works
- Whether a MARS session can safely be used as a persistent MCP connection for the lifetime of an OpenWorker conversation

## Implementation Status (2026-08-29)

Phase 1 (session-scoped MARS/Action Gateway MCP connector, OpenWorker-owned approvals) is implemented, tested, and PR'd. What changed from the plan above, and why:

### The compatibility spike resolved differently than expected

DigitalOcean's "Managed Agents Design Partner Guide" (Aug 2026) landed in the repo mid-implementation. It resolved several of this plan's open questions with better answers than the ones assumed above:

- **There is a real, public, installable Python SDK**: `pip install pydo==0.39.0-beta.2`, with `pydo.action_gateway.ActionGatewayClient`. This plan's "SDK Adapter Versus MCP Adapter" section correctly anticipated the SDK-for-control-plane / MCP-for-data-plane split, but assumed the SDK's REST shape would need to be reverse-engineered or guessed. It doesn't — `session.create(actor_id=..., permissions={...}, tools=[...])` returns a `Session` object whose `.id` and `.url` are exactly the two values this integration needs (session id, per-session MCP URL). The implementation calls this SDK directly (`coworker/connectors/action_gateway.py`) instead of a hand-rolled REST call, run through `asyncio.to_thread` since the SDK is sync-only.
- `pydo` is declared as an **optional** dependency (`pip install 'openworker[action-gateway]'`), imported lazily — mirroring the existing Bedrock/`boto3` pattern — so the base install stays free of it. A user who hasn't installed the extra gets a clear "pydo is not installed" tool error instead of an ImportError leaking out of a turn.
- The guide **confirms the endpoint ambiguity this plan flagged is real**, not just suspected — its own Codex and Claude Code examples show two different MCP URL shapes (`/mcp/session/<id>` vs `/mcp/<id>`) side by side. Because the implementation uses `Session.url` from the SDK rather than constructing the URL itself, it never has to pick between them.
- The guide's own MCP walkthrough explicitly says to set the session's policy to `allow` for all tools "so your application can manage approvals" — direct external confirmation of this plan's Option A (MARS permissive, OpenWorker's PermissionEngine is the sole gate). Implemented as documented; Option B remains out of scope.
- Toolbelt/tool selection turned out to be a session **tools=** parameter (which tools the session's catalog exposes at all — omit for "all tools"), distinct from the permissions policy. A pinned toolbelt reference is passed as a `"toolbelt:name@version"` string inside that same list, not as a rules entry with an implicit allow — matches the SDK's `normalize_permissions`, confirmed by reading the installed package's source rather than guessing from the snippet in this document.

### Where the implementation deviates from this plan by design

- **No new "MARS session per turn" control loop was built into the engine** — session creation happens lazily, once per OpenWorker `session_id`, inside the existing `prepare_mcp_tools` hook (`coworker/server/manager.py`), and is cached on the `SessionManager` for the life of that conversation. This satisfies "one MARS session per OpenWorker conversation" without adding a new subsystem.
- **Actor identity is derived from the OpenWorker `session_id`** (`openworker:<session_id>`), not a separate authenticated-user concept — this codebase is a single-tenant desktop app with no broader user identity than a conversation, so session-scoped actor isolation is the correct level for now. If a genuine multi-user deployment appears later, this mapping is the one place to revisit.
- **The "OpenWorker filter should never be treated as the only security boundary" guidance is honored by leaving the local `include_tools` narrowing OPTIONAL**: when the connector's "Allowed tools" field is blank, no local narrowing is applied and the Action Gateway session's own `tools=` selection (and the token's own account-level Action Gateway permissions) is the sole boundary — exactly the "MARS-side selection is primary, OpenWorker-side is an optional secondary narrowing" reading of that section.
- **Tool risk classification (Phase 2) was deliberately NOT implemented.** No `ConnectorToolDef` entries exist for any Action Gateway tool name. Every Action Gateway tool call therefore requires approval (`requires_approval=True`, fail-closed) regardless of whether the vendor would call it read-only — exactly what this plan's Risk Classification section asks for as the first-release default. Adding real classifications (e.g. `exa_web_search` as read) is future work once the actual catalog is exercised against a live account.
- **Phase 3 (dedicated connector UI) needed no new frontend code.** The connector was added as a normal `ConnectorDescriptor` (`auth="api_token"`, three fields: token / allowed tools / toolbelt). OpenWorker's existing generic "add connector" form, per-session/persona connector toggle, and approval-card UI all work unmodified — a new `mcp_dynamic` descriptor flag (alongside the existing `mcp_url`) is the only schema change, telling the backend "this connector's MCP endpoint is minted per session, not fixed," while leaving the GUI's rendering logic untouched (it already treats "no `mcp_url`" as "show the manual field form").
- **Phase 4 (MARS-side approval bridge) remains out of scope**, as planned.
- **Remote session revocation on disconnect is best-effort and not yet wired to the actual delete call in every path** — disconnecting the connector drops every local per-session MCP connection and the seeded config immediately; the DigitalOcean-side sessions are left to their own expiry once the token is gone. Full remote teardown on every disconnect is a documented follow-up, not a correctness gap (no token, no further access).
- **Structured cross-system audit correlation (the plan's `openworker_session_id` / `mars_actor_id` / `mars_action_session_id` field list) was not added** — tool calls still show up in OpenWorker's existing audit/approval trail (as `mcp__do-action-gateway__<tool>`), but there's no dedicated correlation record joining that to the Action Gateway session id beyond application logs. Flagged here rather than silently dropped.

### Test coverage

`tests/test_action_gateway_connector.py` covers descriptor shape, connect/disconnect lifecycle, per-session actor isolation (two sessions never share a connection or an actor id), session reuse across repeated turns within one conversation, fail-closed approval on every surfaced tool, graceful handling of a missing connection, and a real (non-mocked-at-our-own-boundary) exercise of the `pydo` SDK call shape. It extends the existing `test_mcp_connectors.py`-style approach (stub the connection layer, never hit a live endpoint) rather than introducing a parallel test framework, per this plan's Test Plan closing note.

## Addendum (2026-08-30): the tool-catalog translation layer

Real-account testing (see the PRs stacked on this one) surfaced an architectural fact this plan couldn't have known in advance: Action Gateway's actual MCP endpoint (`tools/list` on the session's own MCP URL) **always** returns exactly three meta-tools — `action_search`, `action_invoke`, `action_code` — never the concrete tools a session was scoped to. Confirmed live across a plain-tools session, a toolbelt session, and an unscoped session (6802 tools). A concrete tool can only be discovered through a separate REST endpoint (`GET /tools`, session/actor identified by header — not the MCP protocol at all) and can only be *called* by wrapping it in an `action_invoke` envelope; there is no direct `tools/call` for e.g. `exa_web_search` itself.

This meant the original design (§"Relevant OpenWorker Functionality" → generic MCP tool wrapping) would only ever have surfaced three generically-named tools to the model, never `mcp__do-action-gateway__exa_web_search` — regardless of how a connector's tool/toolbelt selection was configured. Not a bug to fix so much as a wrong assumption in the original architecture mapping, corrected here:

- `coworker/connectors/action_gateway.py` gained `fetch_catalog` (the REST discovery call) and `build_action_tool_callables` (synthesizes one real OpenWorker tool per catalog entry, each internally routing through `action_invoke` — the indirection is invisible to the model and the approval UI).
- This only runs when the connector has an explicit tool/toolbelt selection; an unscoped session's catalog is thousands of tools, so `prepare_mcp_tools` (manager.py) falls back to the plain meta-tool trio when nothing is selected — synthesizing callables for "everything" would contradict this plan's own "selected tools should be the default" guidance.
- Every synthesized tool stays fail-closed (`requires_approval=True`) exactly as before; each catalog entry's vendor-provided `annotations.readOnlyHint`/`destructiveHint` (present in the real `GET /tools` response) is a principled basis for real Phase 2 risk classification later, but is not wired into approval by this change.
- Verified against a live account end to end: a real toolbelt (`jira-update@1`) correctly resolved to 57 real Jira tools, each registered as `mcp__do-action-gateway__jira_*` and independently approval-gated, with `action_invoke` fully hidden inside the callable.