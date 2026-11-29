# Provider capability matrix

**Research date:** 2026-11-29  
**Scope:** OpenCode only, first usable release  
**Status:** Research complete for the documented v1 server surface; no live smoke test performed; M3 is not accepted.

## Decision snapshot

The repository's recorded target environment has OpenCode v1.19.4 installed. Keep the current adapter design on the v1 server API for now so the project does not silently switch runtimes or alter the user's installed setup. Treat v1.19.4 as a legacy compatibility target, not a current upstream recommendation.

Upstream's release page lists v1.19.6 (2026-11-17) and v2.4.1 (2026-11-23). Maintainer responses state that v1 now receives only critical fixes and that active development is on v2, which is a separate implementation. Before any live M3 smoke test, make an explicit version decision: either test and pin the latest v1 patch that is compatible with the recorded v1 API, or plan a deliberate v2 adapter migration. Do not silently upgrade or claim v2 compatibility.

## Documented v1 server surface

The official v1 server documentation describes:

- opencode serve --hostname 127.0.0.1 --port <port> as a headless HTTP server. Defaults are 127.0.0.1 and port 4096.
- OPENCODE_SERVER_PASSWORD enables HTTP Basic authentication. The default username is opencode; OPENCODE_SERVER_USERNAME can override it.
- GET /doc publishes the server's OpenAPI 3.1 specification. The adapter must validate the installed server's actual spec instead of assuming the current online spec is identical.
- GET /global/health returns server health and version.
- POST /session creates a session; GET /session/status reads session statuses.
- POST /session/:id/prompt_async queues a prompt and returns 204 without waiting for the agent turn to finish.
- GET /event streams server-sent events. Its first event is server.connected; session events include execution, message, tool, permission, and status activity.
- GET /session/:id/message reads message history; GET /session/:id/diff reads the session diff.
- POST /session/:id/abort requests cancellation.
- POST /session/:id/permissions/:permissionID responds to a permission request.
- GET /provider and GET /provider/auth expose provider and authentication-method metadata. The platform must not read, export, or log provider secrets.

### Adapter consequences

1. Launch only a private foreground server, explicitly bound to 127.0.0.1, with a platform-generated high-entropy password and an ephemeral available port.
2. Never enable mDNS, remote access, wildcard binds, or browser CORS for the embedded server.
3. Treat the prompt response as admission, not completion. Persist the platform run first, then correlate SSE events and reconcile after disconnect by querying session status and message history. Do not assume SSE is a durable event log.
4. Translate native permission requests into the platform's default-deny approval records. Never auto-approve a command or file write merely because OpenCode labels it safe.
5. Fetch native diffs for display, but keep platform checkpointing and workspace review as the authoritative recovery boundary.
6. Verify the installed version and its live /doc schema at startup. Unknown versions, missing endpoints, and schema mismatches disable the adapter.

## Security finding: no built-in sandbox

OpenCode's own security documentation explicitly says the agent is not sandboxed. Its permission system is a user-experience control, not a security boundary. The agent can use shell, file, and web tools; OpenCode recommends a container or VM when true isolation is required.

This is a hard M3 gate:

- The platform must not treat OpenCode permission prompts as process isolation.
- Do not launch real agent execution against a user's normal project until the platform has an independently verified isolation boundary for project files, credentials, child processes, listeners, and resource usage.
- If the isolation primitives are unavailable or fail their startup probe, live execution remains disabled.
- A local loopback bind and HTTP password protect the server API; they do not sandbox the agent or restrict what its tools can access.

### Pinned v1.19.4 API contract findings

The v1.19.4 source contract differs from some newer API documentation:

- GET /agent returns agent information and permission rules; it does not expose an effective tool map.
- GET /experimental/tool/ids returns the registered tool IDs.
- POST /session/:id/prompt_async accepts an agent name and a boolean tools map. The server converts that map into per-session permission rules; the permission evaluator uses the last matching rule.
- GET /mcp reports MCP server status. The platform must require its own remote MCP server to be connected.
- POST /session/:id/permissions/:permissionID uses a response field. The platform client restricts replies to once or reject and never sends persistent approval.
- GET /event sends JSON event envelopes containing id, type, and properties; the server also emits connected and heartbeat events.

These contracts are fixture-tested in the adapter work. A live v1.19.4 smoke test remains pending and must fail closed on any schema mismatch.

### Candidate constrained-tool architecture (not yet verified)

A safer M3 design may keep the OpenCode server away from the project tree and expose only a remote HTTP MCP server owned by the platform:

- Run OpenCode in a bubblewrap/Landlock environment with a private working directory and only its required runtime/configuration mounted.
- Configure the default agent with a final wildcard deny rule. For every prompt, query /experimental/tool/ids and send an explicit tool allow/deny map that permits only the platform MCP tools. The v1 server may still expose built-in tool schemas to the model; its permission service must deny their execution. These rules are not an OS sandbox.
- Disable Code Mode, local stdio MCP, plugins, LSP, and child-process tools where supported, then verify the effective configuration against the pinned server version. Do not rely on permission settings as a security boundary.
- Expose only a remote HTTP MCP endpoint from the platform, authenticated with a per-run random token. The platform MCP server must enforce project/workspace boundaries, default-deny approvals, and bounded request/response sizes.
- Do not launch a local stdio MCP command from OpenCode, because that would create another child process in the provider process's security context.
- Treat the MCP server as an application capability boundary, not a replacement for OS isolation. Verify the exact v1.19.4 configuration behavior and tool catalog with fixtures and a local smoke test before relying on it.

This architecture is a design candidate, not a completed security control. Network/listener containment and process cleanup still need independent tests.

## Terms and data handling

OpenCode's Terms of Use (effective 2026-11-25) cover its website, inference product, and hosted software; the terms state that open-source software users run themselves is governed by its own license. The terms also state that third-party model providers' retention policies apply to content sent to those models. For this local-server integration, do not assume OpenCode hosted-service terms grant rights to use any separate model provider. This repository does not claim that a provider account, subscription, or OAuth flow is approved for automated use. Before a live smoke test, record the selected provider, authentication mode, applicable provider terms, eligibility requirements, and data-handling constraints. If a provider requires a minimum age or guardian consent, those requirements must be met; do not bypass them. Do not copy credentials into the platform database or task/event logs.

## Recorded target-host isolation preflight

The recorded Arch Linux Chromebook preflight (2026-11-25) found:

- bubblewrap 0.13.1 and unshare are installed; unprivileged user namespaces are enabled.
- bubblewrap user, PID, mount, IPC, UTS, and cgroup namespace smoke tests succeeded.
- Landlock ABI 11 worked unprivileged.
- cgroup v2 exists, but the user cgroup mount is not writable/delegated; aggregate cgroup resource limits are not currently available.
- bubblewrap network namespace isolation with --unshare-net failed in the tested seccomp context. Network isolation is therefore unverified and must be treated as unavailable.
- No successful installation or test of Docker, Podman, Firejail, slirp4netns, or pasta is recorded.

A bubblewrap plus Landlock design is a candidate for filesystem and process containment, but it is not a complete sandbox yet. The current Git process supervisor's user/PID namespace checks do not prove that an OpenCode agent is isolated. Network/listener containment, child-process cleanup, credential separation, and aggregate resource limits remain open gates.

## Go / no-go

| Area | Finding | Status |
|---|---|---|
| v1 server API | Officially documented; installed schema still must be probed | Conditional |
| Session lifecycle | Create, prompt async, status, message history, abort documented | Conditional |
| Event stream | SSE documented; reconnect requires reconciliation | Conditional |
| Permissions | Native request/reply documented; platform mapping and default-deny tests required | Conditional |
| Authentication | Basic auth via OPENCODE_SERVER_PASSWORD documented | Conditional |
| Version support | Recorded install is v1.19.4; upstream v1 is critical-fixes-only | Legacy target |
| Process isolation | OpenCode explicitly provides no sandbox | **NO-GO** |
| Live provider execution | No isolated smoke test has been run | **NO-GO** |

M3 can proceed with fixture-based protocol work and a disabled-by-default process manager. M3 cannot be marked accepted, and real provider execution cannot be enabled, until the version decision, isolation gate, and opt-in live smoke test pass.

## Sources

- [OpenCode v1 server documentation](https://github.com/anomalyco/opencode/blob/dev/services/site/src/docs/v1/content/server.mdx)
- [OpenCode security policy and threat model](https://github.com/anomalyco/opencode/blob/dev/SECURITY.md)
- [OpenCode releases](https://github.com/anomalyco/opencode/releases)
- [OpenCode changelog](https://opencode.ai/changelog?area=sdk%2Cterminal%2Ccore%2Cextensions&page=2)
- [OpenCode terms of service](https://opencode.ai/legal/terms-of-service)
