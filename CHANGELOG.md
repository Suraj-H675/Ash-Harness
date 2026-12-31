# Changelog

All notable changes to Ash are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versioning follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Removed
- Breaking library change: retire the in-process executable skill API
  (ash.tools.skills, ash.tools.registry, ash.tools.skill_writer, and
  ash.tools.skill_types) and the optional AshLoop executable-skill nudge.
  Use declarative SKILL.md instructions or isolated executable plugins instead.
  No existing user skill files or configuration are automatically changed.

### Fixed
- Show the selected setup or resume choice before accepting it in a small
  terminal.
- Distinguish a failed history search from an empty result. Recent matches
  remain selectable, and editing the search retries history lookup.

### Development tooling
- Smoke-test backup, refusal of invalid or unconfirmed restores, and the
  preservation of newer session data through the installed CLI.

## [0.6.1] - 2026-11-24

### Changed
- Account for opaque ChatGPT-plan reasoning transport separately from model
  text and speed up offline context estimation without changing its results.
- Include bounded, redacted historical edit-path hints in opted-in automatic
  context restarts. The new window must still verify actual workspace state.

### Fixed
- Preserve structured permission output regardless of whether `--json` is
  placed before or after the permission subcommand.
- Include the active session ID in actionable headless recovery instructions.
- Preserve verified command identity and exit status in tool-free recovery
  reports, enforce reporting budgets, and publish completion atomically.

### Development tooling
- Require complete terminal and verification evidence in coding comparisons,
  including detecting edits after the last successful test.

### Upgrade notes
- This is a package-only upgrade from 0.6.0; the session database remains at
  schema v23. Automatic context continuation remains opt-in. Competitive
  coding performance improvements have not yet been established in live
  independently graded comparisons.

## [0.6.0] - 2026-11-24

### Added
- Ash Crew v1: persistent, owner-scoped coworkers, governed responsibilities,
  scheduled and signed-event investigations, an activity inbox, and exact
  owner-approved workspace corrections. Model execution and access remain
  explicitly scoped; unattended workers do not inherit unrestricted tools.
- Guarded model-oriented multi-file patches, targeted file discovery,
  bounded background-process output waits, and inspectable coding activity.
- Explicit long-horizon context continuation and opt-in OpenAI Responses
  server-side compaction on supported provider routes.

### Changed
- Improved coding tool discovery, source-navigation budgets, patch error
  diagnostics, and verification headroom under context pressure.
- Bound opaque reasoning replay to compatible model routes and effective
  credential identity. Refuse incompatible replay rather than discard state.
- Strengthened durable tool-call state transitions, interruption recovery,
  checkpoint inspection and approval previews. Opted-in continuation can
  recover from attested harmless navigation refusals without replaying tools.
- Expanded installed-wheel first-use, upgrade/resume, sandbox, terminal and
  protocol verification on supported Linux and macOS hosts.

### Upgrade notes
- Opening a v0.5.1 session database (schema v21) with v0.6.0 migrates it to
  schema v23 after creating a validated `before-v23-migration` backup. Package
  rollback alone does not reverse this migration. To return to v0.5.1,
  preserve newer work, restore the compatible v21 backup while v0.6.0 is
  installed, and then install the older immutable release. See the
  [maintenance guide](docs/guides/MAINTENANCE.md#roll-back-across-a-session-schema-migration).
- Automatic context continuation remains opt-in; live comparative coding
  reliability is still being evaluated.

## [0.5.1] - 2026-10-24

### Fixed
- Verified downloaded release checksums against the downloaded bytes before installation.
- Made `ash repair` reinstall the exact verified release instead of treating a matching version as already installed.
- Reported provider connectivity and completion verification separately, avoiding false success or failure for routes without a supported model catalog.

### Changed
- Moved CLI argument declarations into a dedicated parser module without changing command behavior.

### Upgrade notes
- This is a package-only upgrade from 0.5.0. The session database remains at schema v21; no additional data migration is required.

## [0.5.0] - 2026-10-24

### Added
- Added Agent Skills discovery from shared user and trusted-workspace skill
  directories.

### Development tooling
- Added checkout-only Ash Explorer for bounded CLI probes and
  evidence-verified model-directed runs. It is not included in the release wheel.

### Changed
- Added bounded directory listing, filename globbing, and literal text search
  to coding tools. Command results now report exit status for failure recovery.
- File checkpoints now record post-edit permission modes. Recovery checks
  those modes for new checkpoints while preserving hash-based behavior for
  existing checkpoints.
- New turn-journal rows omit raw prompt text, and durable compaction preserves
  provider-visible context.

### Fixed
- Preserved completed file work during interruption and recovery, and bounded
  searches, public web operations, and automation webhook dispatch.
- Improved provider result handling, URL validation, and streamed secret
  redaction.

### Security
- Updated dependencies to patched security releases.

### Upgrade notes
- A 0.4.6 session database uses schema v20. Release 0.5.0 advances it to
  v21 and creates a `before-v21-migration` backup before adding the nullable
  `file_checkpoints.after_mode` column. See [Maintenance and recovery](docs/guides/MAINTENANCE.md#roll-back-across-a-session-schema-migration)
  before upgrading if you may need to roll back the package.

## [0.4.6] - 2026-10-17

### Fixed
- Prevented a second Ash process from clearing, replacing, pausing, or
  resuming a Goal while another process is executing a turn in that session.
  Goal progress can no longer be misattributed to a replacement objective.
- Reported session-in-use contention with an actionable retry instruction
  rather than suggesting a database repair.

### Upgrade notes
- This is a package-only upgrade from 0.4.5. There is no session database
  schema migration; existing sessions and Goals are preserved.

## [0.4.5] - 2026-10-17

### Fixed
- Kept package-manager progress on stderr so managed `ash update --apply --json`
  and `ash repair --json` return parseable JSON during installation.
- Raised the minimum Rich version to 14.3.0 for the terminal grapheme API
  Ash uses. Minimum-dependency CI now retains the resolved minimum versions and
  invokes pytest through Python to collect tests reliably.

### Upgrade notes
- This is a package-only upgrade from 0.4.4; there is no session database
  schema migration. Managed upgrades install the compatible Rich dependency.

## [0.4.4] - 2026-10-14

### Fixed
- Rejected unsafe session forks across project boundaries or active turns.
- Improved Ctrl-C cancellation in interactive setup and model pickers, and
  preserved PTY output and child-exit handling during cancellation and cleanup.
- Classified OpenAI client stream failures as provider errors and reported
  stale signed-plugin updates without exposing an internal traceback.

### Upgrade notes
- This is a package-only upgrade from 0.4.3; there is no session database
  schema migration.

## [0.4.3] - 2026-10-13

### Changed
- Improved coding-context freshness and relevance with faster repository
  ranking, active-file prioritization, and nonblocking repository-map refresh.
- Improved deferred tool discovery, coding-agent handoffs, and local-model
  native-tool setup and diagnostics.

### Fixed
- Rejected incomplete OpenAI, Groq, and DeepSeek model streams before they can
  finalize a tool call, and redacted configured credentials from streamed
  provider errors. Provider-test JSON failures now reach stdout as JSON.
- Strengthened cancellation and restart recovery for managed subprocesses,
  background agents, remote MCP tasks, tool results, and concurrent reads.
- Preserved interrupted-turn usage and stop conditions, and improved terminal
  interaction, approvals, recovery reporting, and durable automation feedback.

### Upgrade notes
- Opening a 0.4.2 session database with 0.4.3 migrates schema v19 to v20 to
  retain archived remote MCP task handles. Ash creates a validated
  `before-v20-migration` backup before migrating an existing database.
- Rolling back the package to 0.4.2 does not downgrade a v20 database. To
  return to 0.4.2 after opening 0.4.3, restore the compatible v19 backup
  first, while still running 0.4.3. Preserve any work created after migration
  separately before restoring; see the maintenance and recovery guide.

## [0.4.2] - 2026-10-11

### Fixed
- Preserved SQLite POSIX locks for the optional workspace memory index when
  multiple connections or processes use the same index. Memory index file
  identity and permissions are now checked without opening and closing extra
  database/WAL descriptors that could invalidate a live SQLite connection's
  locks. A real cross-process WAL regression guards the boundary.

### Upgrade notes
- This is a package-only upgrade from 0.4.1 with no session or memory database
  schema change. As with the 0.4.1 integrity fix, upgrading cannot repair data
  already damaged under a previous version.

## [0.4.1] - 2026-10-11

### Fixed
- Preserved SQLite advisory locks across concurrent Ash processes. Permission
  checks no longer open and close extra database/WAL descriptors that could
  release another live SQLite connection's POSIX locks, unlink active WAL
  sidecars, or corrupt durable state.
- Settled unattended automation cancellation when its monitor finishes but the
  provider operation remains pending. Cancellation now takes the existing
  bounded cleanup path and records an interrupted outcome if it cannot prove
  that the operation stopped.
- Preserved durable background-agent task state during concurrent tool
  shutdown; delegating tools no longer close state borrowed from the owning
  spawn tool.
- Included still-unresolved interrupted-tool outcomes in resumed headless JSON,
  stream-JSON, and text output without retrying ambiguous side effects. Error
  classification remains correct for runtimes without recovery state.

### Upgrade notes
- This is a package-only upgrade from 0.4.0; the session database schema stays
  at v19. The SQLite lock fix prevents the reproduced concurrent-process
  corruption path but does not repair data already damaged under an older
  version. See [Maintenance and recovery](docs/guides/MAINTENANCE.md).

## [0.4.0]

### Upgrade notes
- The published `0.3.1` release uses session schema v18. Opening an existing
  profile with `0.4.0` migrates it to v19 to persist a per-session permission
  mode and first creates a validated `before-v19-migration` database backup.
  Rolling the package back to `0.3.1` does not downgrade the database; restore
  the v18 backup while running `0.4.0` before reinstalling the older package.
  See [Maintenance and recovery](docs/guides/MAINTENANCE.md#roll-back-across-a-session-schema-migration).

### Added
- Added property-based state and crash recovery checks, terminal PTY
  integration, and an opt-in network chaos test against a synthetic provider
  endpoint.

### Changed
- Replaced the full-screen transcript view with a retained terminal interface
  for the active turn. Completed turns use native terminal scrollback, while
  bounded current-turn rendering keeps the composer, status row, and approval
  choices visible.
- Kept session model and reasoning choices with their durable session and
  restored them on resume. Live and explicitly resumed sessions now remain
  protected from retention cleanup.
- Kept provider and planner requests within declared model limits. The planner
  stays on the active provider and records its usage against the turn.
- Scoped tool lifecycle state, approval input, and background agents to their
  owning session and invocation. A2A turns and session creation are serialized
  per context.

### Fixed
- Preserved completed work during cancellation and shutdown. Timed-out
  subprocesses and failed parallel tool batches now clean up without hiding
  uncertain side-effect outcomes or replaying ambiguous mutations.
- Hardened imported session and planner input. Imported system-role instructions
  are rejected, and session discovery redacts credentials.
- Bounded MCP request and notification deadlines and SSE event sizes. HTTP/SSE
  streams now close when their turn disconnects.
- Preserved UTF-8 across streamed subprocess chunks and reclaimed transcript
  history during streaming and turn shutdown.
- Fixed terminal session switching, retention, narrow-screen picker navigation,
  approval interruption, and help-overlay behavior.

## [0.3.1] - 2026-10-06

### Added
- Added opt-in POSIX PTY execution for foreground commands and managed
  background jobs, including interactive input, Bubblewrap/scoped
  sandbox/process-tree controls, bounded output, and controlling-TTY
  verification for TTY-required coding CLIs. Docker-sandbox and macOS
  `sandbox-exec` PTY requests fail closed where Ash cannot preserve the required
  process/terminal ownership guarantees.

### Changed
- Strengthened browser/interface conformance evidence with a real Chromium
  localhost-app journey and a real `AshClient` + SQLite remote-control UI
  journey; both are included in hosted browser CI.

### Fixed
- Corrected the 0.2.0 upgrade/rollback documentation: the published 0.1.0
  release creates schema-v16 session databases, which 0.2.0 migrates through
  v17 to v18 after preserving a schema-v16 pre-migration backup.

## [0.2.0] - 2026-10-03

### Upgrade notes
- The published `0.1.0` session database uses schema v16. Opening it with
  `0.2.0` advances it through v17 to v18 to add pricing provenance and the
  maintained FTS5 transcript index. Ash creates a validated
  `before-v18-migration` backup beside the database before migrating. Rolling
  the package back to `0.1.0` after `0.2.0` has opened that database also
  requires restoring that compatible v16 backup; package rollback alone does
  not downgrade user data.

### Added
- Added enterprise provider routes and identity flows for Azure OpenAI, Amazon
  Bedrock, and Vertex AI, plus stronger live model discovery, capability truth,
  same-provider credential rotation, and current OpenAI/Anthropic/Gemini model
  semantics.
- Added production-grade multi-agent/workspace ergonomics, including stronger
  isolated worktree execution, durable/background orchestration boundaries, and
  optional per-custom-agent `provider/model` routing with consistent in-process,
  subprocess, and nested-agent behavior.
- Added the complete browser/web parity layer: guarded interactive browser
  control, signed-in browser state reuse, public web retrieval, remote/browser
  control surfaces, and explicit exact-loopback origins for testing local web
  applications without opening LAN/private-network access.
- Added stronger extension authoring and lifecycle UX with validate/inspect,
  provenance and deprecation reporting, command/agent inventory, signed catalog
  metadata, and a documented local development workflow.
- Added first-party remote operator access through `ash remote` and a same-origin
  browser control UI, with session selection/transcript restore, streamed turns,
  steering, and explicit live approvals on the authenticated HTTP/SSE boundary.
- Added full-text durable session transcript search scoped to the current
  project, backed by a schema-v18 FTS5 migration with bounded redacted excerpts
  for both operator and read-only model retrieval.
- Added user-experience hardening across first-run setup, progressive provider
  selection, tri-state project trust, session-only model/mode explanations,
  permission-mode help, interrupted-turn recovery inspection, same-release
  repair, and clearer Doctor/reset maintenance guidance.

### Changed
- Release publication now depends on the complete reusable supported-host CI
  workflow, and the release smoke requires the installed wheel's exact Ash
  version to match the immutable release tag before publication.
- Closed the finite provider, agent/workspace, web/computer interaction,
  extensibility, interface/access, UX, and final adversarial parity programs at
  explicit product boundaries rather than feature-count equivalence.
- Tightened provider/model capability and pricing truth so unknown or
  unverified metadata stays conservative instead of inheriting optimistic
  defaults.
- Clarified context compaction as deterministic extractive summarization with
  no hidden helper-model call, preserving durable anchors across repeated
  compaction cycles while retaining the recent live window.
- Unified runtime package identity so CLI, JSON-RPC, MCP, and LSP advertise the
  installed Ash package version instead of release-specific literals.

### Fixed
- Hardened local-runtime stream cancellation, provider failover and credential
  rotation, macOS process-group cleanup, ACP notification ordering, and several
  provider-specific compatibility paths discovered during parity verification.
- Fixed stale public claims and help text around provider authentication scope,
  JSON-RPC transport, browser runtime actions, LSP advisory operations, process
  capabilities, and whole-product parity boundaries.

### Security
- Kept local browser access fail-closed through user-owned exact loopback
  origins, request interception, proxy enforcement, and loopback-only DNS
  validation; LAN/private-network and mixed-address resolutions remain blocked.
- Preserved fail-closed trust and remote-control boundaries across project
  configuration, approvals, A2A/HTTP access, extension provenance, and agent
  isolation while expanding the supported UX around them.

## [0.1.0] - 2026-10-02

### Added
- Added live interactive `/mcp status` reporting with text and JSON output,
  transport/auth state, discovered-tool counts, and bounded redacted errors.
- Added MCP `2026-07-28` stdio dual-era detection: connections now probe
  `server/discover` with modern request metadata, strictly validate discovery
  results, fail deterministically for modern-only servers or advertised newer
  versions, reject recognized unsupported-version errors without legacy
  fallback, and fall back to the proven legacy `initialize` handshake only on
  unrecognized errors or timeout.
- Added MCP `2026-07-28` Streamable HTTP request metadata support for
  compliant clients: tools now validate statically reachable `x-mcp-header`
  annotations, reject invalid names, locations, duplicates, and limits, and
  mirror method, resource/tool identity, and primitive parameter values into
  required HTTP headers using the specification's Base64 sentinel encoding.
- Added compatibility for the deprecated MCP HTTP+SSE transport: the client
  opens one persistent event stream, discovers the POST endpoint before
  initialization, resolves and enforces its origin, routes requests and
  notifications to the discovered endpoint, matches early asynchronous replies,
  dispatches server messages, bounds event sizes and buffered replies, and
  fails closed when discovery is missing or invalid.
- Added MCP `tasks/list` support with capability fail-closed checks, opaque
  cursor pagination, cursor-loop protection, bounded page traversal, and strict
  task-state validation for remote task observability.
- Exposed `/mcp tasks` to aggregate live task state across connected servers,
  showing IDs, status, optional status messages, and per-server lookup errors
  without interrupting healthy servers.
- Added `/mcp cancel SERVER TASK_ID`, backed by capability-gated MCP
  `tasks/cancel`, strict task validation, server identity binding, and explicit
  cancelled-state reporting.
- MCP required-task waiting now proactively opens `tasks/result` when a task is
  `input_required`, then resumes validated polling so server-initiated input
  flows can proceed while preserving timeout, cancellation, and fallback rules.
- Added protocol-version-aware Streamable HTTP GET/SSE support for negotiated
  pre-2026 sessions: standalone server-to-client events are dispatched through
  the existing request/notification handlers, `405` disables the channel,
  reconnects honor SSE retry timing and `Last-Event-ID`, and the stream stops on
  session replacement or disconnect.
- Added authenticated remote JSON-RPC 2.0 at `/rpc` on the existing HTTP
  server, reusing the validated SDK methods with bearer auth, rate limiting,
  strict JSON parsing, bounded payloads, bounded concurrent batches, standard
  parse/protocol responses, and `204 No Content` for notifications.
- MCP required-task waiting now consumes optional `notifications/tasks/status`
  updates to wake immediately and adopt the full task state, while preserving
  bounded polling for missed notifications and existing timeout, cancellation,
  terminal-failure, and result semantics.
- Added signed plugin catalogs with pinned Ed25519 publisher keys, strict JSON
  parsing, bounded catalog sizes, canonical signature verification, sequence
  metadata, exact Git revision digests, and manifest identity checks for
  catalog-driven installs. Set `ASH_PLUGIN_CATALOG` to enable verification;
  installs without a signed catalog retain existing HTTPS Git behavior.

### Fixed
- Hardened plugin lifecycle installation and replacement with bounded immutable
  snapshot validation/publication, descriptor-relative no-follow traversal,
  anchored Git temporary checkout setup, bounded tree traversal descriptors,
  and fail-closed extension-state reads. Documented the trusted host and
  OS-account boundary for hostile same-principal host mutation while retaining
  normal POSIX plugin lifecycle support.
- Restored interactive `/reload-plugins`, which now performs its atomic
  component refresh instead of returning before the reload call.
- Fixed interactive MCP status/refresh dispatch so the handler is reachable,
  `--json` is parsed before validation, and targeted recovery reports the
  requested server correctly.
- Closed a `path_prefix` permission-rule escape by lexically resolving
  traversal segments before workspace-prefix matching, so approved directory
  scopes cannot match sibling or outside paths through `..`.
- Deferred Windows CI until Windows parity work resumes so Linux/macOS checks
  are not marked failed by the known platform backlog.
- Routed interactive REPL command and turn failures through the shared error
  taxonomy so users receive stable categories and actionable remedies.
- Recorded subagent token and cost usage in one durable transaction,
  restored explicit pricing precedence over built-in defaults, and exposed
  background graph cost aggregates.
- Prevented approved-sprint input substitution from applying to turns that
  did not create a new sprint.
- Preserved case-correct Windows system environment variables in scrubbed
  command environments and bounded CI tests at 120 seconds with verbose test
  names so platform hangs identify the exact case instead of blocking the
  workflow.
- Restored cross-platform CI correctness for Windows-only type analysis and a
  Linux-specific Bubblewrap regression test.

### Added
- HTTPS Git plugin installation with explicit refs, shallow temporary
  checkouts, removal of Git metadata, and full reuse of local plugin manifest,
  dependency, component, replacement, and enablement validation.
- Experimental MCP task execution for tools that declare `execution.taskSupport:
  "required"`, with capability validation, bounded polling and timeout,
  `tasks/result` retrieval, terminal-status handling, and cancellation through
  `tasks/cancel`.
- `/capabilities` displays the active model's runtime manifest, including
  tools/vision/reasoning/local status, context/output limits, and whether the
  evidence came from a dynamic manifest or the static/default registry.
- Native Anthropic reasoning and citation evidence extraction for thinking,
  redacted-thinking, and web-search result blocks, carried through provider
  chunks into provider-neutral completion outcomes.
- Full-screen exact-scope approval editor for selecting which arguments are
  persisted in a project permission rule, with all/none/cancel shortcuts.
- Browser `browser_upload` tool that safely attaches one bounded workspace file
  to a referenced file input using scoped reads, sensitive-file rejection, and
  bounded payload checks.
- Browser `browser_screenshot` tool that returns bounded PNG evidence as a
  canonical image block with digest metadata and fail-closed size handling.
- `/mcp refresh` reloads trusted project/plugin MCP configuration atomically and
  reports connected/failed server state without restarting Ash.
- Durable web citations for successful search and fetch tool results, including
  bounded source metadata, snippet digests, provider/status provenance, and
  model-visible citation payloads.
- Bounded framework diagnostic summaries for pytest, MyPy, and Ruff results,
  exposed to both durable tool results and model-visible tool responses.
- Tool-specific permission grammar with safe `path_prefix` workspace matching
  and hostname-based `domain` matching for URLs/domain arguments, exposed via
  `ash permissions`.
- Structured provider-input provenance reporting through `/context
  --provenance`, including source, trust class, token/truncation accounting,
  content digest, and untrusted-content policy metadata.
- Live dynamic model discovery through `/models --refresh`, rendering endpoint
  catalogs alongside static/configured models with explicit failure handling.
- Dynamic Ollama tool-capability detection from model metadata, cached per
  provider instance, with context-length reporting and fail-closed local fallback.
- `ash ollama pull` executes local model downloads through strict validation, a
  scrubbed environment, bounded output, timeout cleanup, and process-tree
  termination.
- Extended lifecycle hooks for context compaction, runtime configuration
  changes, and permission rule/mode changes with redacted bounded payloads and
  event-loop-safe dispatch.
- Submission-time expansion for `@symbol` and `@mcp` mentions through the
  bounded attachment pipeline, including fail-closed resolution, provenance
  marking, and token-budget enforcement.
- Extended interactive `@` completion for fuzzy workspace symbols and live
  connected MCP resources.
- Explicit prompt-injection isolation: every provider request includes an
  untrusted-content boundary, and tool responses are labeled as data with an
  embedded-instruction warning.
- Structured bounded diagnostics for compiler, lint, and pytest-style failures
  returned by `run_command`, with model-visible path, line, symbol, code, and
  message fields.
- Model catalog improvements: configured custom-provider models appear in
  `/models`, and `/model` displays known capabilities plus context/output
  budgets before switching.
- Deny-with-feedback approval flow that records bounded user feedback in the
  durable tool-call ledger and returns it to the model for corrective retry.
- Selectable approval diff layouts with persisted `unified`/`side-by-side`
  configuration, bounded side-by-side rendering, interactive controller wiring,
  and CLI switching through `ash diff-mode`.
- Selectable dark/light terminal themes with validated configuration,
  project-layer selection, Rich panel styling, prompt-toolkit viewport styling,
  and explicit screen-reader fallback behavior.
- Local-only aggregate model usage metrics through `ash metrics`, with no
  network telemetry.
- Plugin manifest schema v2 with explicit compatibility policy: schema 1 is
  accepted with a deprecation notice, schema 0 and future schemas fail closed.
- Searchable session summaries: session lookup now matches redacted context
  summaries and exposes them in summary metadata.
- Opt-in automatic project-memory indexing with bounded file counts, file
  sizes, trusted-project gating, deterministic shutdown, and exclusion-aware
  selection.
- `ash storage debug-bundle` produces a bounded, redacted structured JSON
  diagnostics file covering runtime, configuration, and database health.
- Tamper-evident permission-mode decision auditing, including schema v11
  migration and regression coverage for chained non-tool decisions.
- Bounded, redacted semantic-memory export for in-memory and FTS-backed
  indexes through `/memory export`.
- Full interactive `/agents --full` status view with durable task identity,
  token budgets, and USD cost usage alongside live worker state.
- Durable graph-consolidation artifacts for delegated agent results, with
  inspectable path evidence and conflict records.
- Regression coverage proving independent read-only tool calls execute
  concurrently, preserve deterministic result order, and preserve durable
  dispatch intent under cancellation.
- Evidence-linked result consolidation for foreground agent DAGs, including
  successful/failed task summaries, path-scoped evidence, and conflict
  detection.
- Durable graph-wide USD cost ceilings for parallel agent DAGs, atomic
  exceedance handling, aggregate cost inspection, and provider-backed
  subagent cost reporting.
- Live persisted sprint-plan state in runtime model context, including
  checklist progress, notes, and bounded budget accounting.
- Built-in USD-per-million-token pricing defaults for current major
  Anthropic, OpenAI, DeepSeek, and Groq models, while preserving explicit
  user overrides.
- Durable graph-wide token ceilings for parallel agent DAGs, atomic usage
  accounting across tasks, terminal failure on overrun, and aggregate budget
  inspection.
- Managed enterprise permission policy from platform administrator files.
  Managed deny and ask rules cannot be overridden by user, project, or session
  rules, while invalid policy fails closed at startup.

### Fixed
- Unified provider readiness: setup, doctor, and runtime construction resolve
  the same endpoint and authentication path for every provider.
- `ash doctor --connect` validates the selected model against the exact
  configured endpoint rather than probing vendor defaults.
- Custom OpenAI-compatible endpoints explicitly declare `auth_mode = "bearer"`
  or `auth_mode = "none"`; anonymous mode never inherits `OPENAI_API_KEY`.
- Fresh interactive runs default to provider setup instead of entering an
  unconfigured REPL.

### Security
- Prevented credential leakage by ensuring doctor probes match the runtime
  base URL exactly; API keys are never sent to unintended endpoints.

### Packaging
- Added package license metadata, project links, classifiers, and a changelog.
- Fixed duplicate `project.urls` tables so the distribution builds with modern
  `setuptools`; expanded CI across Python 3.11 and 3.12.

[Unreleased]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.6.1...HEAD
[0.6.1]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.6.0...ash-v0.6.1
[0.6.0]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.5.1...ash-v0.6.0
[0.5.1]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.5.0...ash-v0.5.1
[0.5.0]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.4.6...ash-v0.5.0
[0.4.6]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.4.5...ash-v0.4.6
[0.4.5]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.4.4...ash-v0.4.5
[0.4.4]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.4.3...ash-v0.4.4
[0.4.3]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.4.2...ash-v0.4.3
[0.4.2]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.4.1...ash-v0.4.2
[0.4.1]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.4.0...ash-v0.4.1
[0.4.0]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.3.1...ash-v0.4.0
[0.3.1]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.3.0...ash-v0.3.1
[0.2.0]: https://github.com/Suraj-H675/Ash-Harness/compare/ash-v0.1.0...ash-v0.2.0
[0.1.0]: https://github.com/Suraj-H675/Ash-Harness/releases/tag/ash-v0.1.0
