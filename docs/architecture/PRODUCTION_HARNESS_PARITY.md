# Ash Production Harness Parity

**Scope:** Linux and native Windows are the development targets. Linux is the
validated runtime. Native Windows runtime support is in progress; its
installed-wheel boundary check does not enable runtime use. macOS is outside
the supported target scope, and WSL2 remains experimental and unverified.
Absent host
capabilities must fail safely rather than downgrade policy.
Authentication includes API keys, custom OpenAI-compatible endpoints, local
model runtimes, optional service-verified OpenAI ChatGPT-plan sign-in, Google
ADC for Vertex AI, the AWS credential chain/SigV4 for Bedrock, and Microsoft
Entra/managed identity for Azure OpenAI. MCP OAuth is part of the remote MCP
transport boundary.

This is the authoritative product checklist. Older roadmap files describe
historical intent and do not prove that a feature works.

This checklist measures Ash against its own required behavior; it is not a
claim that Ash is feature-equivalent to every public harness. Competitor scope
is evidence, not an automatic backlog: gateway/chat-channel/mobile/voice
surfaces matter only when they solve a real Ash product requirement. “Verified
locally” means the Ash implementation and its available tests support the
listed contract. It does not imply production maturity, ecosystem breadth,
native client coverage, or interoperability with every comparator.

## Evidence Rules

- **Verified:** wired into the installed product and covered by appropriate
  end-to-end/integration evidence.
- **Verified hosted:** behavior that specifically depends on a supported host
  or CI environment has also passed on that real hosted environment.
- **Partial:** code exists, but behavior, wiring, portability, or tests are incomplete.
- **Placeholder:** surface exists but returns canned data or targets a nonexistent service.
- **Missing:** no usable implementation exists.
- A feature is not complete until install, CLI/TUI, persistence, and failure paths work.

## “Ash is done” — competitive daily-driver acceptance (2026-11-10)

The owner has established a stronger product-level finish line: **a developer
who already likes Codex CLI, Claude Code, OpenCode, or a comparable coding
agent should be able to switch to Ash and reasonably expect to like using it**.
ChatGPT must explicitly announce **“Ash is done”** only when that recommendation
is warranted by current, reproducible user-path evidence. This does **not**
mean Ash development ends. The earlier M1–M5 and P0–P8 closure decisions
established their *documented release scopes*; they cannot substitute for this
new, experience-based acceptance decision.

The decisive gates are:

1. **Real coding competence:** A predeclared, independently graded set of
   realistic tasks on existing repositories, including multi-file repair,
   feature addition, regression testing, large-project navigation, and
   interruption/resume, works reliably with at least one strong supported
   model. Compare representative tasks with a current leading terminal agent
   under as similar a model, resource budget, and permission policy as feasible.
   Report independent test outcomes, human interventions, requests, time,
   failures and variability; do not cherry-pick successes or conflate a weak
   model's reasoning with a harness bug. The two toy/synthetic coding fixtures
   alone cannot establish this gate.
2. **Smooth first use and ongoing work:** A clean supported-host installation
   leads predictably through trust, model setup, first editing/testing turn,
   diff review, approvals, session resumption, switching models, and useful
   troubleshooting. Verify both a fresh user path and a repeat user's routine
   terminal workflow; accessible/no-color modes must not be second-class.
3. **Safe and durable under stress:** Permission refusal, malicious workspace
   content, filesystem boundaries, secret isolation, cancellation, long
   processes, crashes and ambiguous side effects remain correct through real
   CLI/runtime journeys. No unresolved material security or data-loss defect.
4. **Operationally competitive:** On the same representative tasks, Ash's
   responsiveness, edit reliability, context use, test feedback, diagnostics,
   and operator burden must not exhibit a material disadvantage that would
   make a reasonable experienced user prefer to return to their old harness.
   Feature-count parity, green CI and self-reported model confidence do not
   establish this.
5. **Actually available to new users:** A verified, versioned public artifact
   contains the accepted behavior. The supported Linux installer, upgrade,
   and clean installed-wheel coding flow are green for that release. Claim
   native Windows runtime support only after its own installed coding,
   interruption, and recovery flows pass with platform safeguards intact.
   The Windows wheel boundary check alone cannot close that gate. macOS is
   out of scope; WSL2 remains experimental and unverified. Do not publish a
   new release without its separate authorization.

**Current decision: NOT YET ACCEPTED.** At `113c849` the Linux/Arch source
checkout passed four isolated trust/setup/sessions/interactive-terminal smoke
recipes, and an offline sdist→wheel→fresh-venv installation passed the installed
package smoke. The newly extended smoke also proves an installed, controlled
provider-driven read/edit/test/persist cycle in an explicitly auto-approved,
disposable workspace. These are wiring/packaging proofs, not default approval
UX or strong-model task-quality results. Recent Qwen3.5-4B trials failed
both two-file and three-module tasks, with distinct malformed-provider and
semantic-correctness causes; a proper stronger-model and cross-harness
comparison is still missing. The latest public release is `ash-v0.5.1`
(published 2026-10-24), while current `main` includes 117 later commits; the
public installer therefore does **not** yet deliver the current candidate.
Local evidence is retained outside Git under
`/var/tmp/ash-daily-driver-verify-20261110-113c849/` and
`/var/tmp/ash-daily-driver-wheel-20261110-113c849/`.

**Latest acceptance checkpoint (2026-11-16): NOT YET ACCEPTED.** Ash Crew v1
has completed its agreed local acceptance and has been integrated into local
`main`; that is not full-harness acceptance. The isolated candidate at
`cfababc` passed **18/18 hosted CI jobs**, including the macOS Python 3.12
regression fix. The coding portfolio now contains three separate, sequential
plain-Codex comparisons on the pinned three-module R9 task: both agents
passed in all three, but Codex was faster in each single pair. A different
two-module Rich repair (R12) also passed both agents once. At `534ca18`, a
model-visible large-context atomic-edit selection hint was validated with
local regression tests and one additional R9 pair, but the model chose
individual replacements and no completion-rate improvement is established.
An additional **dependency-free, pinned more-itertools R13** reverse-slice
repair was independently preflighted and then passed both engines on the first
sequential 65K pair (Ash **69.16s**, plain Codex **53.46s**, both visible/hidden
tests and protected-file checks green). Ash used six model requests and six
successful tool calls with no edit rejection. This expands real-repository
coverage but remains one sample per revision, not a stable comparative grade.
The comparative receipts still do **not** independently verify equivalent
native sandbox, network-blocking, or shell approval behavior. Broader task
repetitions, normal interactive workflows, operational competitiveness and a
verified public build containing the current candidate remain unaccepted.
Do not merge, publish, or announce “Ash is done” on these results alone; see
[`CODING_PORTFOLIO.md`](../benchmarks/CODING_PORTFOLIO.md) for the exact grades.

**Linux daily-driver approval evidence (2026-11-16):** The real-process rich
terminal approval test now exercises both Ctrl-C cancellation and an actual
**Allow once** decision at 24- and 80-column widths. In the approved case,
the user-selected command executes exactly once, the completed action is
persisted with approved/dispatched/executed/success flags, the project gains
no persistent permission grant, and a fresh `ash --continue` process uses
the same session without replaying the side effect. Session audit verification
passes and no interrupted-turn recovery is reported. The cancelled path
still denies dispatch and permits a subsequent turn. The focused real-PTY
tests and related lifecycle/recovery/permission/audit suite passed **56 tests**;
this is actual interactive-workflow evidence, **not** a complete first-run,
new-user install, strong-model interactive or macOS approval acceptance.

**Fresh-home first-use CLI evidence (2026-11-17):** A separate real Linux
TTY/accessibility-mode journey now starts without an Ash model or user
configuration, explicitly declines trust in an unfamiliar project, completes
interactive setup for a disposable local OpenAI-compatible endpoint, and
persists the selected route. Setup discovers a model without making a model
completion request. In the same CLI session, two distinct **Allow once**
decisions authorize a source edit and a test command; the repaired source
passes its executable check, protected files are unchanged, and durable tool
records show approval, dispatch, execution and success. The workspace stays
untrusted and has no persistent permission grants. `ash doctor --connect`
verifies the saved route without a completion request; a fresh `ash --continue`
process restores the same session without replaying either side effect, and
the audit verifies before and after resume. The related first-run, provider,
approval, session, permission and audit suite passed **168 tests**. This
first establishes source-checkout CLI wiring with a deterministic local test
provider; it is not a strong-model task-quality result, a rich-terminal
walk-through, or macOS interactive validation.

**Installed-wheel first-use gate (2026-11-17):** After correcting the hosted
macOS test environment's `python3` search path, the full supported CI matrix
passed **18/18** at `d9b6d0e`. Independently, a wheel built from an sdist
with pinned `uv 0.12.17` was installed into a fresh isolated environment;
the real first-use CLI journey and existing installed-wheel smoke both passed
with no source `PYTHONPATH`. The same first-use test now offers a strict
installed-interpreter mode: it rejects editable source imports, and the
artifact-install CI lane runs that test against its freshly installed wheel.
Both source and wheel modes passed locally; the automated **hosted wheel
first-use step** still requires its own successful CI run before acceptance.
These checks do not establish public release installation, strong-model
interactive performance or complete macOS onboarding usability.

**Interactive review and model switching (2026-11-17):** The same real source
and isolated installed-wheel first-use paths now exercise `/diff --turn`
after an approved edit in a non-Git workspace. The checkpoint review displays
the exact removed and added source lines without requesting another model
completion. A subsequent `/model` switch to a second discovered model on the
custom provider routes the next real completion to that model, persists the
session selection for fresh-process resume, and leaves the saved user default
unchanged. Both paths passed locally, including the installed-wheel CI-style
invocation; hosted verification of this extension remains pending. This is
provider-routing/UX evidence with a deterministic local server, not a model
quality comparison.

**Approval preview bounds and redaction (2026-11-17, local):** Real terminal
approval review previously bounded diff *lines* but could still retain an
unbounded argument rendering or a very long single diff line. It also
redacted argument fields but not the raw edit diff itself, allowing
credential-shaped values to appear in the approval transcript. The terminal
now caps rendered arguments and diff content separately, warns explicitly
when either is truncated, and redacts sensitive diff values with an explicit
notice. Actual tool arguments, sandbox decisions, and edit preflight semantics
are unchanged. Red-first tests established all three problems; the combined
approval/UI/secret and real-terminal regression suite passed **275 tests**.
Hosted verification at the new revision is still pending.

**Opaque-history `/compact` refusal (2026-11-17, local):** Manually forcing
local compaction on a session containing opaque provider reasoning correctly
fails closed, but the resulting `ContextBudgetExceededError` previously
escaped the interactive slash-command handler and terminated the CLI.
A real PTY regression first reproduced the exit-code-1 failure, then
confirmed that Ash now reports the classified context error and
`/restart-context` recovery guidance without exiting. `/status` and `/exit`
remain usable, and the original durable messages and context summary stay
unchanged. The provider-replay protection and compaction implementation have
not been weakened; hosted verification remains pending.

**Opaque reasoning and model changes (2026-11-17, local):** An in-place
`/model` change previously updated the session's provider without checking
its durable assistant history. That could carry opaque reasoning replay state
from the previous provider or model into an incompatible request. Ash now
refuses such changes while replay state remains, preserves the original model
and transcript, and directs the user to `/restart-context` with an explicit
handoff. A real terminal test verifies the refusal and a successful switch
after a handoff. When the primary provider fails before output, a failover
chain likewise refuses to forward historic opaque replay state to a backup;
a healthy primary and ordinary stateless failover remain usable. The new
initial guards did **not** establish safe route affinity after a prior
successful backup. The follow-up checkpoint below adds durable source-model
ownership while retaining the original fail-closed model-switch behavior.

**Durable model and credential-profile replay affinity (2026-11-17, local):**
A red-first reproduction showed a successful backup response retaining opaque
reasoning without the source model's identity; a reconstructed runtime then
retried the recovered primary with that state. A follow-up separate-process
test exposed the second boundary: a model route can itself contain an ordered
credential pool, and a new process resets that pool's active profile. Model
identity alone would therefore let a different credential profile receive
opaque state. Ash now persists the actual producing `provider/model` and the
active **logical credential-profile ID**, when present, alongside each new
assistant replay-state item and native Responses checkpoint, outside the
canonical provider payload. Credential bytes, tokens, and API keys are never
persisted. Profile IDs identify configured slots (for example, an environment
variable name or credential-helper slot), not a cryptographic fingerprint of
the credential value; changing the secret behind an unchanged slot is not
detectable by this metadata.

Continuation resolves one consistent model and optional profile from *all*
durable assistant replay metadata. Failover selects exactly one matching
provider/model child; a credential pool then selects only the exact recorded
profile and does not rotate to another profile if it is missing, cooling down,
or unavailable. Replay without a durable session identity, multi-profile replay with no
verified profile, conflicting profile labels, missing/duplicate model routes,
and unavailable owners fail closed with `/restart-context` guidance, before
opaque state is dispatched. Legacy state without a verified profile ID is
refused through every credential pool, including a currently single-profile
pool: current configuration cannot prove which slot originally produced the
state. Native checkpoint installation validates and persists optional profile
ownership as part of the same child transaction. Credential-profile telemetry
for resumed requests resolves the actual owner route rather than reporting the
configured primary's profile.

The new red-first integration test launches **two separate OS processes through
the real Ash CLI entry point**, each with a fresh provider registry and local
HTTP fixture: process one fails over from the primary model, rotates from a
rejected credential slot to the successful backup slot, and persists opaque
state; process two starts with the primary model and first credential slot
healthy, but sends the replay only to the exact backup model and recorded
credential profile. The fixture verifies that neither recovered alternative
receives the state. This is a deterministic local test-provider simulation,
not a live provider-network or cross-account compatibility test. The earlier
conservative manual `/model` transition rule remains unchanged. Adversarial
database tampering, secret replacement behind a stable profile ID, and broader
real-provider combinations remain unverified; provider failover remains
**Partial**. The preceding model-owner-only checkpoint passed hosted CI
[#44145180094](https://github.com/Suraj-H675/Ash-Harness/actions/runs/44145180094)
with 18/18 jobs green; this credential-profile follow-up must be judged against
its own hosted run on the exact follow-up commit, not inherit the earlier pass.

**Credential-material replay affinity (2026-11-22, implementation candidate):**
The stable-profile gap is now guarded with a second, private proof. Ash derives
a domain-separated HMAC key from the existing permission-restricted provider
replay key, then binds each durable opaque state item to the credential identity
that produced it, its provider/model route, logical profile, exact state, and
session lineage. The database stores only a versioned nonce and keyed tag; raw
credentials and unkeyed credential hashes are never stored. The tag is removed
by structured redaction, including session exports. Forked sessions share their
root-lineage scope so a valid branch keeps the original replay behavior.
Transcript imports preserve ordinary messages and tool-call records, but
strip untrusted provider replay and compaction authority. They therefore
continue as stateless imported history rather than attempting opaque replay.

First-party API-key routes compare the in-memory key material with endpoint and
provider scope before dispatch. ChatGPT-plan credentials use the validated
issuer and subject from Ash's auth store, so access-token refresh for the same
account remains replayable. Vertex can use a stable service-account principal
when Google ADC exposes one; ADC sources without a verified principal remain
unbound. Other providers or custom adapters without a reliable identity can
still complete stateless turns, but any newly returned opaque state from them
will require `/restart-context` before it can be replayed. Changing a key or
helper result behind an unchanged profile is refused before provider dispatch;
legacy state without a binding is preserved but also requires an explicit
restart handoff. Server-side compaction's route binding remains a separate
mechanism.

The source includes a two-process real-CLI test against a local HTTP provider
that uses the actual fake API-key material as its provider identity and request
authorization. It checks same-key resume and changed-key refusal, including
preserved session state and audit integrity. The restricted Codex sandbox could not bind the test server, but the chief's
trusted-host run on 2026-11-23 passed both positive and negative two-process
HTTP cases. A separate, independently authored real-credential holdout also
passed both cases against the candidate after implementing the documented
provider identity hook. The chief independently verified imported untrusted
metadata is stripped at import, without losing ordinary conversation content.
No live provider request or model spend is part of this validation.

**Adversarial route-review correction (2026-11-23, candidate):** An
independent read-only review identified that the OpenAI Python SDK can inherit
`OPENAI_BASE_URL`, `OPENAI_ORG_ID`, and `OPENAI_PROJECT_ID` even when Ash passes
`base_url=None`. The original credential-binding scope did not reliably follow
that effective HTTP destination or the organization/project selected for
OpenAI-compatible SDK routes. The corrected proof reads the effective base URL,
organization, and project from the same cached first-party-owned SDK client
used for dispatch; changing ambient variables after its construction does not
silently change the proof. Unverifiable externally injected SDK clients cannot
attest opaque replay ownership, and unexpected credentialed remote plaintext
HTTP destinations are rejected. Google Vertex ADC refreshes now read token and
principal in one locked snapshot and recheck the active request's binding at
the actual SDK token callback. This does not independently authenticate an ADC
implementation's account semantics; it trusts the credential provider for
that assertion. Lightweight custom provider adapters remain usable for
stateless calls, but cannot replay opaque history without a verifiable family
and credential identity. Existing synthetic native-compaction fixtures now
provide explicit fictional test identity rather than bypassing the guard.

The exact `dd5dd80` hosted run `45101772320` **failed** in the Python 3.12
full integration lanes because old fake providers lacked `provider_family`.
This regression has since been reproduced and corrected in the isolated
follow-up candidate, with all 96 integration tests and a 657-test adjacent
provider/session suite passing locally; a new exact-commit hosted Linux/macOS
CI result is still required before integration. Persisting a successful answer
without a binding when the private key store fails still conservatively blocks
later opaque replay; clearer immediate continuity feedback is a separate
lower-priority reliability issue, not a demonstrated cross-credential leak.

**Later coding evidence (2026-11-10):** The first ChatGPT-plan coding replay
passed the synthetic two-file fixture with GPT-6 Luna and the synthetic
three-module `event-log` fixture with GPT-6.1 Sol. The intervening Luna
three-module attempt failed from transient provider transport, not an
independently established coding defect. Separately, GPT-6.1 Sol passed
the first two **real, pinned upstream repository** regression replays:
`python-hyper/h11` chunk footer validation and `urllib3/urllib3` response
header normalization, each with original-source red/reference-fix green
preflight, a model-visible test, a model-hidden oracle, strict file protection,
approved tool execution, and verified session audit. See
[the real-repository baseline](../benchmarks/REAL_REPOSITORY_BASELINE_2026-11-10.md).
These are one trial each, and both real-repo tasks edit one module. The
multi-module and feature/task-recovery gates, statistically useful repetitions,
head-to-head leading-CLI comparison, and current public release remain open.
**The “Ash is done” decision stays NOT YET ACCEPTED.**

**Additional existing-repository evidence (2026-11-10):** A historical
two-production-module `urllib3` proxy-redirect bug now also passed
independent visible/hidden oracles after both `connectionpool.py` and
`poolmanager.py` were edited through the real CLI. It took a 65,536-token
request-context window and a 250,000-token total-turn budget (179,569
prompt tokens across nine requests, 77.15 seconds total). Earlier separate
trials failed at the artificially limited 32K context and 120K total budget,
respectively, without violating permissions or falsely reporting success.
See [budget-sensitive multi-module receipts](../benchmarks/REAL_REPOSITORY_BASELINE_2026-11-10.md).
This is genuine progress on multi-module repair, **not** evidence of efficient
context use or stable completion across repeated matched trials. Feature
implementation, long-running recovery, larger navigation tasks, head-to-head
comparison and public-release gates remain open.

**Existing-repository feature addition (2026-11-10):** A separate
`urllib3/urllib3` task predeclared the new URL authentication convenience
properties and verified red original/green upstream reference on both
visible and sealed behavioral oracles. GPT-6.1 Sol implemented the feature
through Ash's real CLI at 32K request context and 120K turn budget, edited
only `src/urllib3/util/url.py`, ran the authorized test, passed both oracles,
and produced a valid audit (38.34s total; six model requests). See the
[real-repository baseline](../benchmarks/REAL_REPOSITORY_BASELINE_2026-11-10.md).
This adds evidence for **one scoped feature implementation**, not broad
feature-design reliability or competitive coding efficiency. Acceptance
remains **NOT YET**.

**Context-efficiency follow-up (2026-11-10):** An instrumented same-task
replay of the two-module urllib3 repair identified explicitly requested
large file reads (up to 70K source characters), with ~87K characters of
tool-result history resent on later requests. Simply halving the default
`read_file` size did not improve the result and was reverted. A focused
search-then-range-read description, keeping execution and trust semantics
unchanged, completed the original **64K request / 120K turn** benchmark
in **two separate trials** (77,491 and 85,300 prompt tokens). The original
unguided trial failed at that budget, but the two guided passes are still
too few to establish general reliability or a competing-harness advantage.
See [the controlled context investigation](../benchmarks/REAL_REPOSITORY_BASELINE_2026-11-10.md).
The broader acceptance remains **NOT YET**.

**Requested-model-matched exploratory CLI comparison (2026-11-11):**
Ash now supports a model-validated `--reasoning-effort` for one-shot turns.
On the same pinned h11 repair and with requested GPT-6 Luna xhigh on both
sides, Ash completed in 83.90 seconds and passed the visible and sealed
hidden oracle, while Codex CLI + local Poteto produced correct code and
passed both oracles but did not terminate within the same 170-second limit.
The environments, tool affordances and workflow policies were not equivalent;
this is **not** a head-to-head competitive acceptance. See
[the comparison limitations and receipts](../benchmarks/COMPARATIVE_H11_2026-11-11.md).

**Fairness correction (2026-11-11):** The prior Codex result invoked the
owner's Poteto skill workflow and cannot represent plain Codex. A new
plain-Codex h11 trial, with user configuration/rules ignored, host skill
discovery suppression requested, and a model-neutral user task, completed
successfully in 56.61 seconds with both independent oracles green. The
updated protocol subsequently bypassed the account overlay and used
an isolated native Codex binary with a memory-backed private
authentication copy, no personal plugin/skill/profile files and a
separate temporary HOME/XDG profile. On a **paired identical-user-input**
h11 run, Ash passed both independent oracles in **56.57 seconds** and
isolated plain Codex passed in **46.52 seconds**, with 170-second
limits and requested GPT-6 Luna xhigh. System prompts, tools, context
limits and permission semantics remain different; a single pair does
not establish a general competitive winner. See
[the scored paired evidence](../benchmarks/COMPARATIVE_H11_2026-11-11.md).

**Second matched-requested-context coding comparison (2026-11-11):**
The real pinned urllib3 URL-authentication feature was run with
identical user-prompt SHA-256
`4171e7ee9ba43fdc3efd4a01660da2463a85f0661d28209846b0b0c117c36bb2`,
requested GPT-6 Luna xhigh, requested 32,768-token context windows and
a 170-second limit. Both independently passed visible and hidden
oracles, edited only `src/urllib3/util/url.py`, preserved protected files,
and terminated successfully. Ash took **82.89 seconds**, and isolated
native Codex took **71.70 seconds**. Both runners discarded their
preflight historical-reference checkout before model execution.
Private receipts are under
`/var/tmp/ash-fair2-urllib3-url-auth-luna-xhigh-20261111/` and
`/var/tmp/ash-fair2-codex-urllib3-url-auth-luna-xhigh-20261111/`.
This single additional pair reinforces **an efficiency investigation**,
not a general competitive ranking: the native tool/runtime overheads,
system prompts, turn budgets and provider token accounting differ.

The successful Ash trial included one refused strict line-range edit,
followed by recovery. Codex uses context-located patch hunks
(see [Codex's upstream file-update implementation](https://github.com/openai/codex/blob/main/codex-rs/apply-patch/src/file_update.rs)),
while Ash already exposes unique-content replacement and a guarded
unified-diff patch tool. Investigate whether Ash's existing tool
selection/guidance can reduce avoidable retries without weakening
uniqueness, SHA checks or mutation approval. No production edit semantics
have been changed based on these two timings.

**Evidence integrity improvement:** Future comparator receipts fingerprint
both oracle source bodies, reject mismatches and report verified equality
separately from full grader-environment parity. The two historical paired
receipts predate this field and must not be retroactively represented as
independently hash-attested.

**Safe edit-selection follow-up (2026-11-11):** Codex's native patch
implementation locates context hunks and tolerates several relaxed matches,
while Ash intentionally rejects ambiguous, stale and non-exact edits.
Rather than port more permissive matching, Ash now prioritizes its existing
unique full-line replacement mode in model tool guidance. A failed strict
range edit diagnoses whether the exact old block occurs uniquely elsewhere,
or is ambiguous; it **never relocates or applies** a mismatched range.
Adversarial tests cover shifted lines following an earlier edit, repeated
blocks, stale SHA-256, and indentation-only near matches.

One Ash-only identical-task replay of `urllib3-url-auth-feature` with
GPT-6 Luna xhigh, 32K requested context, and 120K turn budget passed
both independent behavioral oracles and the audit in **74.56s** (six
model requests, 51,615 prompt tokens, zero rejected edits), compared
with the earlier passing Ash run's **82.89s** (seven requests, 64,747
prompt tokens, one rejected edit). Both runs preserved protected files
and cleaned isolated credentials. These are **one run per variant**, not
reliability or speed significance; model decisions differ between runs.
The comparison to native Codex remains the separate requested-model-
matched but system/tool-policy-unmatched exploratory evidence above.
Private replay evidence:
`/var/tmp/ash-edit-hint-urllib3-auth-luna-xhigh-20261111/result.json`.

**Reasoning-aware context finding (2026-11-11):** On the harder pinned
`urllib3-proxy-redirect` two-module task, the fair-input Ash run
exhausted its context before editing; longer-budget read-heavy replays
also failed without a source edit. Local masking and deletion of old
read-only call/result pairs passed deterministic tests but never
activated in the live subscription-backed Responses sessions because
assistant calls carried opaque reasoning replay state. OpenAI's
[preserved-reasoning guidance](https://developers.openai.com/api/docs/guides/preserved-reasoning)
warns that modifying the prefix before retained reasoning items can
invalidate that state. The speculative active-turn masking/deletion
experiment was therefore retired rather than shipped.

The replacement guard leaves the provider-visible input unchanged if it
contains opaque replay state and still fits the input limit. If rewriting
would be necessary, it fails closed with an explicit explanation; it
never silently drops reasoning or claims it performed a valid checkpoint.
The native SDK offers `/responses/compact`, but one bounded synthetic
probe through the existing ChatGPT-plan OAuth route returned HTTP 401
(`hardened_oauth_rule_missing`). That result does **not** imply the
endpoint is unavailable to API-key-backed providers.
The conservative reasoning-state guard remains safety work, **not a
passing fix** for the benchmark.

**Explicit context checkpoints (pending live native acceptance):** The
checkpoint implementation now serializes a bounded complete Responses
replacement input window, including retained user items and the final
opaque compaction item. It stores that window in one child-session
provider-state envelope and expands its items unchanged on replay.
Synthetic session/replay and concurrent-source tests pass, including
model and permission-mode changes during in-flight compaction. Native
compaction remains disabled for production providers because the installed
OpenAI SDK has not been validated against a live compact response. Strict
SDK model validation rejects the documented retained user input item, but
normal SDK HTTP parsing accepts it. The prototype now captures raw SDK
HTTP JSON instead of round-tripping through the incompatible generated
model and verifies the complete replacement array using a mocked SDK
transport. Duplicate JSON keys, malformed/oversized responses and
unsupported retained content are rejected before child creation. The
currently verified retained content contract is text-only; native
compaction remains disabled for unverified output types. Restart and
checkpoint children explicitly clear inherited parent context summaries,
even when the parent has zero stored messages. Rejected remote outputs
and transport exceptions cannot leak original provider text through
chained formatted tracebacks.
The local-first
`/restart-context` path creates a new child containing a
user-provided, redacted handoff instead of old reasoning or tool actions.
The parent history, approvals and audit stay unchanged, and both paths
refuse unresolved or ambiguous work. Native compaction is currently
verified only with a synthetic Responses client, not a live API-key
invocation. See [context checkpoint usage](../guides/CONTEXT_CHECKPOINTS.md).

Reassess these gates from **current** source, supported-host runtime, and
independent results. Explicitly state what remains open; do not repeat
historical “parity closed” language as a fresh daily-driver endorsement.

## Public Benchmarks

- Claude Code official docs: <https://code.claude.com/docs/en/overview>,
  <https://code.claude.com/docs/en/sessions>
- Codex CLI docs and source: <https://developers.openai.com/codex/cli/features>,
  <https://github.com/openai/codex>
- Gemini CLI docs and source: <https://geminicli.com/docs/>,
  <https://github.com/google-gemini/gemini-cli>
- OpenClaw source: <https://github.com/openclaw/openclaw>
- Hermes Agent source: <https://github.com/NousResearch/hermes-agent>
- OpenCode source: <https://github.com/anomalyco/opencode>
- Aider source: <https://github.com/Aider-AI/aider>
- Codex Goals: <https://developers.openai.com/cookbook/examples/codex/using-goals-in-codex>
- OpenAI Sign in with ChatGPT for open-source apps:
  <https://developers.openai.com/siwc/token-sharing-open-source>

Research is clean-room: proprietary or leaked source is not used. Public
benchmark framing was refreshed on 2026-10-01 against current official/public
documentation.

## Mission Finish Lines

These are the finite gates for deciding whether the Ash mission is actually
complete. They supersede the previous hardening-phase F1-F5 gates without
reopening already-verified areas mechanically.

1. **M1 — Evidence and claims:** current comparator research, support scope,
   parity statuses, and public claims agree with verified reality. Evidence-only
   gaps are either closed or explicitly scoped.
2. **M2 — Supported-host production core:** Linux and native Windows each
   need realistic evidence for safety, sandboxing, terminal UX/accessibility,
   resource containment, recovery, and security boundaries, with no material
   known production gap. Preserve historical evidence without turning macOS
   or WSL2 into an acceptance requirement.
3. **M3 — Interoperability confidence:** provider, local-model, MCP, LSP,
   browser, and IDE/remote protocol claims have enough real implementation or
   vendor/runtime conformance evidence to justify their support claims.
4. **M4 — High-value harness parity:** evaluate remaining comparator advantages
   by real coding-harness value. Implement the ones that materially strengthen
   Ash (for example durable long-horizon objectives if Ash lacks an equivalent),
   and explicitly reject unrelated scope rather than copying feature counts.
5. **M5 — Final mission audit:** realistic first-run, advanced, interrupted,
   hostile/failure, packaging, performance, security, and maintenance journeys
   are revalidated; docs are truthful; supported-host CI is green; and the final
   benchmark no longer identifies a material core-harness weakness that should
   be fixed before calling Ash first-class and production-worthy.

Current production-foundation gate state: **M1 is closed for the 0.4.0
release claims; M2-M5 remain closed/current.** The 0.3.1 wheel keeps
its earlier README because GitHub published it as an immutable asset. The 0.4.0
release aligns its source and wheel claims with the evidence below. These
milestones establish that Ash is production-worthy within its documented
terminal coding-harness scope. They do **not** establish literal whole-product
parity with every leading harness. Partial capability rows remain qualified
and do not imply broader support than their recorded evidence.

## Whole-Product Leading-Harness Parity Program

The next finite program asks a stronger question than M1-M5:

> Is there any important user need for which a leading current harness makes
> Ash materially second-rate, unless Ash deliberately and defensibly chooses a
> different product boundary?

This is not a feature-count exercise. A comparator capability closes a gap when
Ash matches or exceeds the underlying user outcome, solves it differently with
comparable quality, or explicitly rejects it after current evidence shows that
it would not materially improve Ash. A gate is not closed merely because a
document says so; current implementation, realistic tests, real service/runtime
evidence where warranted, and truthful user-facing claims must support closure.

The program is intentionally finite:

0. **P0 — Production foundation — CLOSED for the 0.4.0 release.** A real
   published 0.1.0 → 0.2.0 → 0.1.0 package/data rollback journey was verified.
   The 0.2.0 release's incorrect description of the published 0.1.0 schema (v17
   instead of v16) was corrected in the published immutable 0.3.1 tag's
   release guide and changelog. The immutable 0.3.1 wheel still contains the
   earlier gate wording. The 0.4.0 wheel README is checked against
   the source README by the installed-artifact smoke test. Its claims use the
   supported-host evidence recorded below. The tag-triggered release workflow
   reruns the supported-host CI gate, checks the tag and package versions,
   smoke-tests the built artifacts, and attests them before publication.
1. **P1 — Provider/model parity — CLOSED.** Close material gaps in provider
   breadth and correctness, authentication/subscription paths, discovery and
   switching, capability metadata, tool/reasoning/multimodal semantics,
   streaming/cancellation, usage/cost normalization, failover/routing, local
   runtimes, onboarding, and real-provider/runtime conformance. Closure requires
   a current comparator pass plus enough real vendor/runtime evidence for every
   support claim that materially depends on external behavior.
2. **P2 — Agent/workspace parity — CLOSED.** Evaluate and close material
   gaps in subagent orchestration, durable/background work, worktree/workspace
   isolation, delegation, steering, recovery, remote execution where it solves
   real coding workflows, and multi-workspace ergonomics.
3. **P3 — Web/computer interaction parity — CLOSED.** Evaluate browser
   control breadth, signed-in browser workflows, web research/fetch ergonomics,
   browser attachment/remote operation, and whether general computer use is a
   justified Ash capability rather than copying broader assistant products.
4. **P4 — Extensibility/ecosystem parity — CLOSED.** Evaluate plugins,
   skills, MCP, hooks, custom commands, discovery, installation, updating,
   provenance/trust, and marketplace/ecosystem experience. Hosted ecosystem
   breadth is work only when it materially improves real Ash usage.
5. **P5 — Interfaces and anywhere-access parity — CLOSED.** Determine
   whether remote access, web UI, messaging surfaces, companion clients, or
   other access modalities solve important Ash workflows; implement justified
   gaps and explicitly reject unrelated product categories.
6. **P6 — User-experience parity — CLOSED.** Benchmark the complete
   journey from installation and onboarding through model selection, coding,
   approvals, sessions, debugging, interruption/recovery, updates, and
   troubleshooting. Close material friction even when the underlying backend
   capability already exists.
7. **P7 — Final adversarial comparator pass — CLOSED for the 0.4.0 release.**
   The final comparator review checked current evidence against OpenClaw,
   Hermes, Claude Code, Codex CLI, Gemini CLI, OpenCode, Aider, and newer
   serious comparators. It found no material user-value gap hidden by Ash's
   architecture or docs.
8. **P8 — Whole-product parity decision gate — CLOSED within Ash's documented scope.**
   Every remaining material comparator advantage is classified with evidence as
   matched/exceeded, solved differently to comparable quality, explicitly
   out-of-scope for a defensible product reason, or still open. Only when no
   important unresolved user need remains may Ash claim whole-product
   leading-harness parity. Literal feature identity is never the criterion.

**Strict re-audit evidence, verified 2026-10-10:** the supported-host proof has
passed, and the 0.4.0 release claims state the resulting gate status. The
evidence is:

- The [immutable 0.3.1 release](https://github.com/Suraj-H675/Ash-Harness/releases/tag/ash-v0.3.1)
  (published 2026-10-06) includes corrected 0.1.0 schema-v16 rollback
  guidance in its tagged source. Its [release CI](https://github.com/Suraj-H675/Ash-Harness/actions/runs/37456186908)
  passed. The GitHub release API reports SHA-256 digests for its immutable
  assets. Its wheel README retains the earlier open-gate wording.
- [Supported-host CI](https://github.com/Suraj-H675/Ash-Harness/actions/runs/38068860363)
  passed the real Chromium browser lane, both Linux/macOS PTY lanes, and the
  Linux/macOS Python matrix. Those were the remaining P5/P7/P8 evidence
  conditions in the strict 2026-10-03 audit.
- The 0.4.0 release keeps the corrected claims in `README.md`. Its package
  smoke test compares the embedded README bytes with that source file.
  The release workflow reruns CI and checks release artifacts before
  publication.

P0/M1, P5, P7, and P8 are closed for the documented scope of the 0.4.0
release. P7's comparator pass found no newly confirmed material gap. P8
classifies the remaining product differences.
This closure does **not** imply native mobile or desktop clients, a messaging
gateway, consumer-assistant feature identity, or support for every provider or
runtime version. New evidence or an unmet coding-harness need can reopen a gate.

### P8 whole-product decision gate — re-audited 2026-10-03; hosted evidence 2026-10-10

P8 classifies the material differences left after the final adversarial pass.
Closure does not mean literal feature identity; it means no important user need
remains both unresolved and inside Ash's defensible product boundary.

- **Matched after P7 — cross-session work retrieval.** Durable session storage
  now has a transactional schema-v18 FTS5 index with migration backup/rebuild,
  current-project scoping, user/assistant-only results, bounded redacted
  excerpts, explicit CLI/session search, and a read-only model tool. Tool/system
  output and other projects are excluded.
- **Matched after P7 — local development browser testing.** Browser automation
  now accepts user-owned exact HTTP(S) localhost/loopback origins, maps matching
  WebSocket origins, enforces the same rule in request interception and the
  outbound proxy, and rejects LAN/private or mixed-DNS answers. This solves the
  local-app workflow without adopting a broad private-network SSRF escape hatch.
  A real Chromium journey now starts a loopback app, navigates through Ash's
  actual browser session/proxy, clicks a local control, observes the resulting
  DOM state, and proves a neighboring unlisted loopback port is not contacted.
- **Matched after P7 — specialist agent model routing.** Custom agents may select
  a canonical provider/model route. That worker clears inherited fallbacks,
  subprocess specifications carry the same resolved child config, nested
  unconfigured children inherit the orchestrator's resolved model, and opaque
  injected provider factories fail closed rather than silently ignoring the
  override.
- **Matched after strict re-audit — TTY-required command interaction.** Current
  comparator evidence shows PTY execution is a real coding-agent workflow, not
  generic desktop scope: Hermes documents PTY use for delegated terminal agents
  such as Codex CLI, and OpenClaw exposes PTY for TTY-required exec workflows.
  Ash now has opt-in PTY execution for foreground commands and managed
  background processes, interactive writes, a real controlling terminal rather
  than only `isatty()` descriptors, bounded/redacted output, existing
  permission/sandbox/process-tree cleanup, and explicit Docker-sandbox refusal
  until container ownership can remain provable across terminal detach.
  Local direct/scoped regressions are green; supported-host/native-sandbox CI is
  the remaining closure evidence.
- **Intentional safety boundary — dirty lead worktrees.** Coder/tester auto
  isolation uses managed Git worktrees and requires a clean lead tree. Ash does
  not silently downgrade a dirty tree to shared mutation; the user can
  explicitly choose shared isolation when that trade-off is wanted.
- **Unsupported by provider policy — Gemini CLI Google-account OAuth reuse.**
  Google's current Gemini CLI terms/FAQ explicitly state that third-party tools
  must not piggyback Gemini CLI/Code Assist OAuth and direct third-party coding
  agents to Vertex AI or Google AI Studio API keys instead. Ash therefore keeps
  its supported Gemini API-key and Vertex identity routes rather than copying an
  unauthorized subscription-auth path:
  https://github.com/google-gemini/gemini-cli/blob/main/docs/resources/tos-privacy.md
  and https://github.com/google-gemini/gemini-cli/blob/main/docs/resources/faq.md.
- **Intentional product boundaries — presentation/ecosystem categories.** Native
  desktop/mobile clients, broad messaging gateways, voice/media, direct remote
  desktop/browser takeover, multi-user hosted service administration, and a
  first-party public extension marketplace remain separate product categories.
  ACP/A2A/HTTP/SDK, user-owned catalogs, and the terminal/browser surfaces cover
  the coding-harness outcomes Ash has chosen to own.
- **Verified rather than reopened — context durability.** Repeated deterministic
  extractive compaction preserves prior durable anchors while newer decisions
  stay in the protected recent window and are absorbed when they age out. The
  architecture specification now matches that zero-extra-model-call behavior.
- **Newer comparator sanity check.** Current Goose evidence adds a native
  desktop app, recipes, MCP Apps, broad MCP extension breadth, ACP provider use,
  and general-assistant workflows, but did not expose another unresolved core
  terminal coding need. Those differences map to already documented interface,
  ecosystem, and product-scope decisions: https://block.github.io/goose/ and
  https://github.com/aaif-goose/goose/releases.

P8 was reopened because the earlier pass had classified the PTY workflow too
narrowly. Supported-host PTY and strengthened browser/interface journeys now
pass in CI (see evidence above). The 2026-10-03 comparator pass found no other
material unclassified coding-harness need within Ash's product scope. The
0.4.0 release closes the publication claim for this scoped decision.

### P8 finish flags

- P8_MATERIAL_ADVANTAGES_CLASSIFIED = CLOSED
- P8_NO_UNRESOLVED_CORE_USER_NEED = CLOSED
- P8_WHOLE_PRODUCT_DECISION_GATE = CLOSED WITHIN DOCUMENTED SCOPE

### P7 final adversarial comparator pass — re-audited 2026-10-03; hosted evidence 2026-10-10

P7 re-audited Ash from both directions: repository truth against public claims,
and implementation-first user workflows against current OpenClaw, Hermes,
Claude Code, Codex CLI, Gemini CLI, OpenCode, Aider, and newer Goose evidence.
Two independent read-only Luna audits were used only as adversarial inputs; all
decisions were rechecked directly against repository/runtime evidence and, where
needed, current first-party comparator documentation.

The pass found three material implementation gaps and closed all three: full-
text project-session retrieval, explicit loopback browser access for local app
testing, and per-custom-agent model routing. It also found and corrected public
claim drift around provider authentication breadth, route-vs-model conformance,
JSON-RPC's HTTP transport, browser help, LSP advisory operations, coding-tool
wording, and the actual deterministic compaction algorithm.

The strict re-audit overturned one earlier classification: PTY support is a
material terminal coding workflow and is now implemented locally rather than
left to external terminals/extensions. Current first-party comparator evidence
includes Hermes' Codex CLI guidance requiring `pty=true`
(https://hermes-agent.nousresearch.com/docs/user-guide/skills/bundled/autonomous-ai-agents/autonomous-ai-agents-codex)
and OpenClaw's exec contract for TTY-only CLIs/coding agents
(https://docs.openclaw.ai/tools/exec). Dirty-tree worktree isolation remains
intentionally fail-closed;
Gemini CLI OAuth reuse is explicitly disallowed for third-party tools by Google;
and desktop/mobile/messaging/voice/multi-user hosted breadth remains outside the
terminal coding-harness boundary. Current Goose did not add an unclassified core
need.

### P7 finish flags

- P7_CURRENT_COMPARATOR_PASS = CLOSED
- P7_REPOSITORY_CLAIMS_AUDIT = CLOSED FOR 0.4.0 RELEASE
- P7_MATERIAL_GAPS_CLOSED_OR_CLASSIFIED = CLOSED
- P7_FINAL_ADVERSARIAL_PASS = CLOSED FOR 0.4.0 RELEASE

### P6 finite closure checklist

P6 is bounded around whether a developer can discover, understand, recover, and
maintain Ash's already-supported capabilities without memorizing internal
commands or reading architecture documentation. It is not a mandate for
decorative UI churn, consumer-product onboarding, or duplicating backend
features that already have a clear operator path.

1. **P6A — First-run and setup clarity — CLOSED.** A fresh user now sees an
   understandable project-trust decision, can choose an inference route without
   first parsing the complete provider catalog, gets detected existing
   credentials/routes surfaced first, and sees a deliberate distinction between
   saved configuration, the non-billable Doctor connectivity/catalog probe, and
   an explicit bounded real completion through ash providers test. Workspace
   trust is tri-state and remembers a safe decline. Runtime startup snapshots
   that decision into config loading so a concurrent trust-store transition
   cannot retain project-controlled config or executable surfaces from an older
   trust state; v1 trust state remains compatible while malformed schema
   versions fail closed.
2. **P6B — Daily interactive discoverability — CLOSED.** Common in-session
   actions are discoverable from the interactive help surface. Model switching
   now states that it is session-only and points to ash setup model for the
   persisted default; ash setup fallbacks is the canonical fallback-chain path
   while the old providers spelling remains a compatibility alias. Permissions
   explains all five modes and their session scope, including the containment
   requirement for safe auto-approve. Long slash-command usages wrap instead of
   forcing descriptions off-screen.
3. **P6C — Interruption, session, and recovery UX — CLOSED.** Ordinary
   cancellation, process interruption, failed turns, session resume/fork,
   file-change undo/rewind, and recoverable session states preserve user work
   and lead to explicit next actions. /recovery and ash sessions recovery render
   the persisted recovery journal, including compensated calls, unresolved files,
   and ambiguous external outcomes with an inspect-before-retry instruction.
   Cancellation/startup point there when attention is required. Fresh-runtime
   recovery tests prove unknown dispatched side effects are not replayed.
4. **P6D — Maintenance and troubleshooting lifecycle — CLOSED.** Doctor,
   config, setup-status, and provider diagnostics now lead directly to safe
   remediation for the material failure paths. Update and same-release repair
   reuse the verified immutable installer, while mutating install commands refuse
   editable/source-checkout invocation. Storage backup/restore remains explicit;
   reset --all truthfully means the default-profile config/session/cache
   categories and states that named profiles/extensions are retained. Package
   removal remains package-manager-owned, with pipx/uv uninstall and user-data
   retention documented rather than duplicated inside Ash. The strict audit
   additionally exercised the real published lifecycle in an isolated managed
   pipx environment: `ash-v0.1.0` with the `observability` extra upgraded via
   `ash update --apply` to the latest immutable release, preserved the optional
   capability, then `ash repair` successfully reinstalled the same release and
   preserved the capability again. The temporary environment was deleted.
5. **P6E — Integrated UX conformance — CLOSED.** Representative fresh setup,
   configured daily-use/help, permission-mode, interruption/recovery,
   broken-config diagnosis, and maintenance journeys were exercised through real
   CLI/PTY paths plus focused runtime tests. The final P6 suite passed **440
   tests**, with separate fresh-loop restart/cancellation recovery tests,
   Ruff/MyPy checks, and git diff --check clean at the checkpoint. A 2026-10-03
   official-doc recheck covered OpenClaw onboarding/Doctor/update, Gemini CLI
   session resume/rewind discoverability, and Hermes update/uninstall ownership.
   Ash deliberately keeps real completion verification explicit rather than
   hiding a potentially billable request in setup, and keeps uninstall owned by
   the package manager.

### P6 finish flags

- `P6A_FIRST_RUN_SETUP_CLARITY = CLOSED`
- `P6B_DAILY_INTERACTIVE_DISCOVERABILITY = CLOSED`
- `P6C_INTERRUPTION_SESSION_RECOVERY_UX = CLOSED`
- `P6D_MAINTENANCE_TROUBLESHOOTING_UX = CLOSED`
- `P6E_INTEGRATED_UX_CONFORMANCE = CLOSED`
- `P6_USER_EXPERIENCE_PARITY = CLOSED`

These flags are the stop conditions for P6. P6 is closed; advance to P7 rather
than continuing visual or wording changes without a demonstrated user problem.

### P5 finite closure checklist

P5 is bounded around whether a developer can use the same Ash runtime safely
from the terminal, an editor/host, automation, or another machine. It is not a
mandate to turn Ash into a general consumer messaging assistant or to build
native desktop/mobile applications merely because broader products ship them.

1. **P5A — Local operator and headless interfaces — CLOSED.** Ash already has
   the responsive interactive CLI/TUI, non-interactive text/JSON/stream-JSON
   modes, durable session resume/fork/tree workflows, accessibility behavior,
   and explicit automation surfaces required for local operation.
2. **P5B — Host and protocol integration — CLOSED.** The Python SDK,
   authenticated HTTP/SSE, JSON-RPC, ACP v1, and A2A 1.0 surfaces already expose
   the supported runtime/session capabilities with bounded admission,
   cancellation, replay, and lifecycle ownership. Optional protocol features
   remain unadvertised where Ash does not implement them.
3. **P5C — Secure remote operator access — CLOSED.** `ash serve` now has a
   first-party `ash remote` terminal client plus authenticated browser control
   surface for session inspection/selection, bounded transcript restore,
   streamed turns, steering, and explicit live approvals. Remote turns bind
   their expected session atomically under the SDK turn lock. The server stays
   loopback-first; non-loopback serving requires explicit opt-in and TLS, while
   the documented Internet-crossing path is SSH/private VPN rather than direct
   exposure. Auth attempts, authenticated requests, connection admission,
   bodies, streams, pending approvals, and approval waits are bounded and
   fail closed.
4. **P5D — Browser/mobile/messaging scope — CLOSED.** A thin same-origin browser
   control UI materially improves access to an already-running coding host and
   is now shipped with the server package. Broad
   Telegram/WhatsApp/Discord/etc. gateways, voice assistants, native
   desktop/mobile clients, device nodes, and a hosted Ash relay remain outside
   core: they create different consumer/team service boundaries without a
   demonstrated coding-harness need. A future concrete workflow can reopen
   that decision.
5. **P5E — Integrated interface conformance — CLOSED with hosted proof.** Focused local coverage
   spans HTTP/SSE, remote CLI, JSON-RPC, SDK session binding, server lifecycle,
   A2A, and ACP. The original real-Playwright/FastAPI journey proves
   authentication, live approval, streaming, and steering. A second Playwright
   journey now uses a real `AshClient`, real SQLite session store, and scripted
   provider to prove durable session switching/transcript restore and that a
   browser-started streamed turn persists only into the selected session.
   Installed-wheel smoke requires all three browser assets, and both UI journeys
   run in the hosted Chromium CI lane, verified green on 2026-10-10 (see the
   linked supported-host run above).

### P5 finish flags

- `P5A_LOCAL_OPERATOR_HEADLESS = CLOSED`
- `P5B_HOST_PROTOCOL_INTEGRATION = CLOSED`
- `P5C_SECURE_REMOTE_OPERATOR = CLOSED`
- `P5D_BROWSER_MOBILE_CHANNEL_SCOPE = CLOSED`
- `P5E_INTEGRATED_INTERFACE_CONFORMANCE = CLOSED`
- `P5_INTERFACES_ANYWHERE_ACCESS_PARITY = CLOSED`

These flags are the stop conditions for P5. The hosted Chromium evidence has
passed; no additional frontend/channel work is implied by this closure.

### P5E closure — current interface evidence

The 2026-10-03 comparator refresh confirms that the important coding-harness
pattern is attachable long-running service access, not literal surface count:

- OpenClaw serves a same-gateway Control UI:
  <https://docs.openclaw.ai/web/control-ui>.
- Hermes serves a local dashboard that can be bound for authenticated remote
  Desktop access, while its messaging gateway is a separate process/surface:
  <https://hermes-agent.nousresearch.com/docs/user-guide/features/web-dashboard>.
- OpenCode supports a long-running service and clients that attach through
  `--server`:
  <https://opencode.ai/v2/docs/cli/web>.

Ash therefore closes the same coding need with one headless runtime, a guarded
HTTP/SSE + JSON-RPC boundary, `ash remote`, the small same-origin browser UI,
ACP for editor hosts, and A2A for agent interoperability. It does not need a
hosted relay, consumer messaging gateway, or native companion application to
claim this bounded interface/access phase complete.

### P4 finite closure checklist

P4 is bounded around whether a real user or extension author can safely add,
discover, inspect, update, and operate capabilities without editing Ash core.
It is not a mandate to recreate every extension type or public marketplace that
exists in a broader assistant product.

1. **P4A — MCP ecosystem conformance — CLOSED.** The current upstream stable
   protocol remains 2026-07-28; Ash's existing hosted official-SDK conformance
   covers that modern revision plus the advertised legacy compatibility,
   lifecycle, interactions, trust, and transport surface. Optional capabilities
   that Ash does not implement remain explicitly unclaimed. Upstream reference:
   [MCP v2 protocol versions](https://ts.sdk.modelcontextprotocol.io/v2/protocol-versions).
2. **P4B — Plugin authoring and lifecycle — CLOSED.** The plugin contract is
   now documented as one end-to-end workflow: conventional/default component
   layout, schema-v2 manifests, immutable no-install validation, inspection,
   trusted project-local edit/reload, user-level copy/install/replace, tracked
   Git/catalog updates, dependencies, publishing, and crash recovery. Ash does
   not add a symlink-style development install because linked plugin trees
   conflict with its snapshot/identity trust boundary; project-local plugins
   already provide the fast iterative path.
3. **P4C — Skills, commands, hooks, and agents — CLOSED.** Verify that the
   non-executable extension surfaces have intentional installation/discovery,
   namespacing, trust, activation, authoring, and lifecycle ergonomics. Prefer
   the standard Agent Skills model; do not promote the legacy in-process
   executable-skill compatibility API into the default runtime. Direct
   user/project components intentionally remain local configuration; reusable
   install/update/provenance semantics come from packaging them as one plugin
   rather than maintaining parallel package managers for every component type.
4. **P4D — Discovery, provenance, and marketplace trust — CLOSED.** Signed
   catalog v2 provides publisher identity, pinned signer material, sequence
   rollback protection, exact source/ref/digest binding, multi-publisher search,
   registered catalog sources, qualified selection, and tracked update
   provenance. Search entries can additionally carry a bounded signed
   human-facing description, and installed inventory/inspection exposes
   recorded managed provenance. Ash deliberately stops at user-owned signed
   catalogs instead of operating a first-party hosted marketplace until real
   adoption demonstrates that hosting/curation solves a material Ash need;
   comparator ecosystem size alone is not a core-harness requirement.
5. **P4E — Integrated extensibility conformance — CLOSED.** Exercise realistic
   install/use/reload/update/uninstall and failure/trust journeys, run a current
   comparator pass, and make the user-facing support claims match the verified
   boundary.

### P4 finish flags

- `P4A_MCP_ECOSYSTEM_CONFORMANCE = CLOSED`
- `P4B_PLUGIN_AUTHORING_LIFECYCLE = CLOSED`
- `P4C_DECLARATIVE_EXTENSION_ERGONOMICS = CLOSED`
- `P4D_DISCOVERY_PROVENANCE_MARKETPLACE = CLOSED`
- `P4E_INTEGRATED_EXTENSIBILITY_CONFORMANCE = CLOSED`
- `P4_EXTENSIBILITY_ECOSYSTEM_PARITY = CLOSED`

These flags are the stop conditions for P4. Once all five are closed with
current evidence, advance to P5 rather than continuing to add extension types
or marketplace features for feature-count parity.

The P4B/P4C/P4D closure slice adds immutable no-install validation and
inspection through `ash extensions validate TARGET` and
`ash extensions inspect TARGET`, exposes managed Git/catalog provenance and
deprecated schema warnings in inventory, documents the complete local
authoring/reload/publishing workflow, and makes signed catalog search useful for
humans with an optional bounded description field. The declarative component
boundary stays intentionally simple: author directly for local user/project
configuration, package as a plugin when the component needs distribution,
namespacing, update, or provenance. Shared extension inventory also covers
custom commands, including project-trust gating and plugin namespacing, rather
than leaving commands visible only through the interactive `/commands` path.

### P4E closure — integrated extensibility conformance

P4E closes after a current implementation and comparator pass rather than by
matching ecosystem size. The focused extensibility gate passes **452 tests**
across plugin lifecycle/recovery, install records, updates, executable runtime,
signed catalogs/marketplaces, instruction skills, hooks, commands, custom
agents, manifest/registry/snapshot behavior, CLI inventory, and slash-command
surfaces. Ruff, targeted Mypy, and diff checks are also clean.

The 2026-10-03 comparator refresh rechecked current first-party extension
workflows:

- OpenClaw provides plugin init/build/validate/pack scaffolds:
  <https://docs.openclaw.ai/cli/plugins/authoring>.
- Gemini CLI provides templates, a gallery, local extension linking, validation,
  and update management:
  <https://geminicli.com/docs/extensions/reference/>.
- Hermes provides first-party plugin and skill-hub workflows:
  <https://hermes-agent.nousresearch.com/docs/guides/work-with-skills/>.
- OpenCode demonstrates that a strong extension model can use ordinary package
  distribution and local project/user plugins rather than requiring a dedicated
  hosted marketplace:
  <https://opencode.ai/v2/docs/plugins>.

Ash keeps the comparator features that solve the same coding-harness needs and
rejects the ones that weaken its boundary or add infrastructure without current
user value. Project-local plugins provide the fast edit/reload loop, so a
symlink-style development install is unnecessary and would conflict with
descriptor/snapshot identity guarantees. A generator/scaffold remains optional
convenience because Ash's declarative plugin layout is already small,
documented, and directly validated. Signed user-owned catalogs remain the
distribution boundary until real adoption justifies operating a hosted
curation service.

No material P4 user need remains unresolved under that product boundary.
`P4E_INTEGRATED_EXTENSIBILITY_CONFORMANCE = CLOSED` and
`P4_EXTENSIBILITY_ECOSYSTEM_PARITY = CLOSED`. The roadmap advances to P5
interfaces and anywhere-access parity.

### P1 finite closure checklist

P1 is split into bounded sub-gates so provider work cannot become an endless
catalog-expansion exercise:

1. **P1A — Provider and enterprise route coverage — CLOSED LOCALLY.** Re-evaluate the
   direct providers, gateways, and enterprise-hosted model routes that serious
   coding-harness users actually need. Ash already covers Anthropic, OpenAI,
   Google AI Studio, OpenRouter, Hugging Face Inference Providers, Vercel AI
   Gateway, DeepSeek, Groq, Mistral, xAI, Together, Fireworks, Cerebras,
   NVIDIA, Ollama, LM Studio, vLLM, and explicit custom OpenAI-compatible
   endpoints. Current comparator evidence established Amazon Bedrock and Google
   Vertex AI as material enterprise routes whose governance and authentication
   could not be represented cleanly by generic bearer endpoints; first-class
   implementations now close that gap without turning provider count into the
   target.
2. **P1B — Authentication and credential resilience — CLOSED LOCALLY.** Preserve the
   verified ChatGPT-plan multi-account path and cross-provider model fallback,
   then close any material same-provider credential/profile rotation,
   subscription/OAuth, expiry, quota, or account-selection gap. Do not borrow
   another product's private credentials or unsupported OAuth flow merely to
   increase auth-method count. Ash now has first-class Azure Entra identity,
   ChatGPT-plan multi-account auth, ordered same-provider API-key profiles, and
   bounded user-owned dynamic credential helpers with forced auth refresh and
   static-profile fallback.
3. **P1C — Model discovery and capability semantics — CLOSED.** Verify that
   model catalogs, aliases, context/output limits, vision, reasoning, native
   tools, usage, prompt caching, streaming terminal semantics, and model
   switching remain provider-owned and fail conservatively when metadata is
   absent or contradictory. Fix concrete incorrect assumptions rather than
   hard-coding fast-changing model lists.
4. **P1D — Local runtime parity — CLOSED.** Close the material difference between
   merely connecting to Ollama/LM Studio/vLLM and a strong local-model user
   journey. Decide with evidence whether Ash should manage runtime/model
   lifecycle itself or integrate cleanly with runtime-owned lifecycle commands;
   validate capability discovery, context sizing, tool calling, streaming,
   cancellation, health/readiness, and realistic coding turns on supported
   local runtimes.
5. **P1E — Real service/runtime conformance and claims — CLOSED.** Run the
   smallest set of live provider/runtime journeys that materially changes
   confidence, keep unsupported claims qualified, and finish with a current
   comparator pass. P1 closes only when no important provider/model user need
   remains materially weaker without a deliberate product reason.

Work P1A-P1E in evidence-driven slices; several may advance together when one
implementation legitimately spans them, but do not declare P1 closed until all
five are resolved.

### P1 finish flags

These are the bounded stop conditions for the provider/model parity phase. Do
not extend P1 with unrelated work once every flag is closed.

- `P1A_PROVIDER_BREADTH = CLOSED`
- `P1B_AUTH_RESILIENCE = CLOSED`
- `P1C_MODEL_CAPABILITY_TRUTH = CLOSED`
- `P1D_LOCAL_RUNTIME_PARITY = CLOSED`
- `P1E_LIVE_CONFORMANCE = CLOSED`
- `P1_PROVIDER_MODEL_PARITY = CLOSED`

P1C's finish condition is satisfied: supported hosted-provider model discovery,
capability/limit semantics, usage, prompt caching, and model switching now use
provider-owned metadata or exact first-party declarations, while missing,
ambiguous, conflicting, or deployment-opaque evidence fails conservative.
P1D's implementation-side finish condition is also satisfied. P1E now has a
current live post-refactor OpenAI journey, the earlier independent OpenRouter
service journey, and a current comparator/claims audit with unexercised routes
still explicitly qualified. All five bounded P1 flags are closed; P2 is next.

### P1 progress — provider correctness slice 1

The first P1 implementation slice fixed confirmed correctness gaps in provider
surfaces Ash already claims rather than expanding the catalog for feature-count
parity:

- OpenAI-compatible streaming now preserves current `reasoning` and legacy
  `reasoning_content` deltas as bounded canonical reasoning instead of silently
  dropping them. The shared path covers the generic OpenAI-compatible adapter,
  DeepSeek, and Groq while retaining Ash's existing no-replay-after-output
  boundary by exposing the accumulated reasoning only with the provider's
  terminal chunk.
- DeepSeek usage now preserves provider-reported prompt-cache hits so cached
  input is not treated as ordinary uncached input by downstream accounting.
- Ollama capability negotiation consumes current declared tool, vision, and
  thinking metadata, retains older metadata/template probing only when the
  current capability field is absent, fails conservatively on malformed
  declared capability metadata, accepts architecture-qualified context-length
  metadata, preserves streamed `message.thinking`, and treats an omitted model
  tag as the documented `:latest` alias during readiness verification.
- Failover capability aggregation no longer advertises a context or output
  ceiling when any child limit is unknown. Failover also binds active
  provider/model identity before each child attempt, so runtime events,
  pricing selection, and observability identify the provider that actually
  served a successful backup rather than pairing the primary identity with a
  backup model. OpenTelemetry retains the requested model separately from the
  response model.

Focused validation after the final boundary changes passes **165 provider,
readiness, failover, and observability tests**. The complete affected
core-loop/failover files additionally pass **184 tests**. Ruff, targeted Mypy,
and `git diff --check` are green.

This slice advances P1C/P1D/P1E but does not close them.

### P1 progress — discovery and switching slice 2

Provider catalog discovery now has one auth-aware dispatch path that returns the
same `ProviderVerification` contract for ordinary API-key/local/custom routes
and first-party OpenAI ChatGPT-plan auth. `ash providers test` and REPL live
catalog refresh therefore cannot silently diverge on which OpenAI credential
path they use.

The REPL keeps successful `/models --refresh` results in a session-local
per-provider cache. Plain `/model` remains instant and network-independent while
merging those refreshed models into its normal numbered picker, so a model that
was discovered live is directly switchable without hand-typing its identifier.
The picker and renderer share one grouped ordering, preventing displayed
numbers from resolving to a different model when a refreshed model belongs to
an earlier provider group. Static/configured models remain available when live
discovery fails.

The complete affected CLI/provider unit files pass **95 tests**. Ruff, targeted
Mypy, and `git diff --check` are green.

P1 remains open. Explicitly remaining: provider-owned capability truth for
fast-changing hosted models rather than stale name heuristics, correct
representation of unknown model pricing instead of implying zero cost, the P1A
enterprise-route decision, supported local-runtime lifecycle and real
Ollama/LM Studio/vLLM conformance, and adapter-level
cancellation/stream-cleanup verification.

### P1 progress — pricing provenance slice 3

Ash no longer treats missing trusted model pricing as evidence that inference
was free. Runtime usage now carries an explicit `cost_known` signal while
retaining numeric `cost_usd` as the subtotal that can actually be calculated
from known rates. If any completion in a turn lacks pricing, the turn and its
SDK/result surfaces report pricing as unknown rather than presenting `$0` as a
complete cost. Automatic Goal continuations preserve the same aggregate rule.

Session storage schema v17 adds a rewind-safe `pricing_unknown_turns` counter.
New turns increment it only when pricing is incomplete; rewinds subtract the
removed turns' persisted provenance and a fully rewound empty session returns
to known-zero state. Pre-v17 sessions with historical token usage are
conservatively migrated as pricing-unknown because older schemas did not retain
enough provenance to prove their stored cost total is complete. Forked sessions
continue to own usage totals independently.

The distinction propagates through `SessionUsage`, SDK results, the terminal
status line, local metrics JSON/text, and durable automations. Automation
schema v4 persists `cost_known`, conservatively marks historical runs with token
usage as unknown, carries the flag through subprocess execution, worker
persistence, CLI/JSON output, and webhook delivery, and never renders an
unknown-priced run as `$0.000000`.

Validation passes **124 session/storage/status tests**, **198 loop/SDK tests**,
and **130 automation tests**. Ruff, targeted Mypy, and `git diff --check` are
green.

P1 remains open. Explicitly remaining: provider-owned capability truth for
fast-changing hosted models, supported local-runtime lifecycle and real
Ollama/LM Studio/vLLM conformance, and adapter-level
cancellation/stream-cleanup verification.

### P1 progress — DeepSeek current-agent compatibility slice 4

DeepSeek's first-party API contract changed materially during 2026, so Ash no
longer advertises the retired `deepseek-chat` / `deepseek-reasoner` model IDs.
The built-in picker now exposes `deepseek-flash` and `deepseek-v4-pro`; still
accepted V4 Flash compatibility aliases retain the same conservative mapping
when entered manually. The exact current manifest used by both runtime and
picker capability resolution records native tools and reasoning for both
models, a 1M context window and 384K maximum output, with vision enabled only
for Flash. Unknown DeepSeek IDs remain conservative instead of inheriting
features from name substrings.

DeepSeek thinking-mode tool use requires every prior assistant
`reasoning_content` value to be replayed exactly on later requests that carry
tools. Ash now captures that provider-required state on all DeepSeek reasoning
completions when durable replay is available, seals the exact UTF-8 text with
AES-GCM, and persists only a bounded opaque canonical `provider_state` envelope.
The profile-scoped seal key is stored through Ash's existing descriptor-anchored
private-store boundary. Restarted provider instances reopen the same key and
restore the exact `reasoning_content` field before network I/O; missing,
malformed, oversized, or tampered replay state fails closed rather than sending
an invalid continuation. Generic persistence keeps sealed state byte-exact
while continuing to redact provider-state variants that may contain plaintext
summaries.

DeepSeek Flash vision remains enabled because its current Chat Completions
contract accepts the same user-only OpenAI `image_url` / base64 data-URL shape
Ash already emits. Built-in DeepSeek dollar pricing was removed because current
first-party prices vary by peak/off-peak window; absent an explicit user rate,
Ash now reports pricing as unknown instead of applying a stale universal value.

Evidence was rechecked against DeepSeek's first-party documentation on
2026-10-02, including:
`https://api-docs.deepseek.com/quick_start/pricing/`,
`https://api-docs.deepseek.com/guides/thinking_mode/`,
`https://api-docs.deepseek.com/guides/vision/`, and
`https://api-docs.deepseek.com/guides/anthropic_api/`.

The full affected provider/loop/CLI gate passes **461 tests**. Ruff, targeted
Mypy, and `git diff --check` are green.

P1 remains open. Explicitly remaining: provider-owned capability truth for
other fast-changing hosted routes such as Groq, the P1A enterprise-route
decision, supported local-runtime lifecycle and real Ollama/LM Studio/vLLM
conformance, and adapter-level cancellation/stream-cleanup verification.

### P1 progress — Groq current-model truth slice 5

Ash no longer treats Groq's model catalog as a timeless static list. The
generic picker now exposes only the current generally available production
text models `openai/gpt-oss-120b` and `openai/gpt-oss-20b`. The older
`llama-3.1-8b-instant` and `llama-3.3-70b-versatile` IDs were removed from
generic defaults because Groq retired them for free/developer tiers in August
2026, while still permitting committed-spend Enterprise access. Those IDs
remain recognized when an entitled account returns them through live model
discovery. `groq/compound-mini` is no longer advertised because Groq
decommissioned it on 2026-09-21. `qwen/qwen3.8-27b` is recognized accurately
when live-discovered but remains non-default because Groq labels it Preview.

Groq capability resolution now combines an exact first-party semantic manifest
with live provider-owned model metadata. Known GPT-OSS models advertise native
tools and reasoning; Enterprise Llama models advertise native tools without
invented reasoning/vision support; Qwen 3.8 advertises tools, reasoning and
vision. Unknown IDs remain conservative. At session capability negotiation the
adapter retrieves Groq's own model record, fails closed for inactive models,
and adopts provider-reported context and max-completion limits instead of
assuming the static documentation value is still current.

The Groq wire path now uses `max_completion_tokens` rather than the deprecated
`max_tokens` request field. Provider-reported prompt-cache hits from
`prompt_tokens_details.cached_tokens` flow into Ash usage accounting. Built-in
pricing for the two production GPT-OSS defaults reflects Groq's current
published input/output rates and 50%-discount cached-input rates; Enterprise
and Preview routes without stable general pricing continue to surface as
unknown unless the user configures an explicit rate.

Evidence was rechecked against Groq's first-party documentation on 2026-10-02,
including:
`https://console.groq.com/docs/models`,
`https://console.groq.com/docs/deprecations`,
`https://console.groq.com/docs/reasoning`,
`https://console.groq.com/docs/prompt-caching`,
`https://console.groq.com/docs/api-reference`,
`https://console.groq.com/docs/model/openai/gpt-oss-120b`, and
`https://console.groq.com/docs/model/openai/gpt-oss-20b`.

The full affected provider/registry/readiness/CLI/loop gate passes **389
tests**. Ruff, targeted Mypy, and `git diff --check` are green.

P1 remains open. Explicitly remaining: supported local-runtime lifecycle and
real Ollama/LM Studio/vLLM conformance, and adapter-level
cancellation/stream-cleanup verification.

### P1 progress — enterprise cloud routes slice 6

P1A is closed at the product/implementation level. Ash now has first-class
enterprise-hosted routes where generic bearer custom endpoints were not an
adequate substitute:

- Google Vertex AI uses an explicit user-owned project and location plus
  Google Application Default Credentials. The optional gcp extra installs
  google-auth with its requests transport. Ash lazily loads ADC, serializes
  refresh, passes an async rotating bearer credential into the shared
  OpenAI-compatible adapter, and retains recent tokens only in memory for
  provider-error redaction. No implicit global location is selected.
- Amazon Bedrock uses the optional aws extra and the official OpenAI Bedrock
  provider rather than an Ash-owned SigV4 implementation. The route targets
  AWS's recommended bedrock-runtime endpoint, supports explicit Region/profile
  scope, resolves partition-aware Runtime URLs through public botocore endpoint
  data, and scopes AWS credential-chain variables into isolated provider
  workers. Native foundation-model and inference-profile listings are exposed
  only as candidates because AWS documents API compatibility separately per
  model; a real Runtime Chat Completions request is the authoritative readiness
  check.

Both enterprise scopes are excluded from project-controlled configuration and
neither route persists cloud credentials. Core Ash remains lightweight:
OpenAI stays >=1.82,<4, while gcp and aws raise only their own optional
requirements. The locked current environment uses OpenAI 3.23; real provider
constructors were exercised with the installed extras, and wheel metadata was
verified to publish the expected optional dependencies.

The full affected provider/message/registry/readiness/CLI/loop/runtime/config/
setup gate passes **704 tests**. The narrower enterprise lifecycle gate passes
**388 tests**. Ruff, targeted Mypy, pinned uv lock validation, diff checks, and
wheel/sdist build validation are green.

P1A closure does not claim live AWS/GCP service conformance; credentialed cloud
calls remain in P1E. Azure OpenAI/Foundry identity work is tracked under P1B
because it is an authentication/credential concern rather than provider-count
coverage.

Evidence was rechecked against current first-party AWS and Google cloud
documentation on 2026-10-02. AWS recommends bedrock-runtime for new
applications, documents SigV4 on the OpenAI Chat Completions route, and states
that native model/profile discovery must be combined with per-model API
compatibility. Vertex's OpenAI-compatible endpoint uses explicit
project/location scope plus short-lived Google Cloud OAuth/ADC credentials.
Primary references:
https://docs.aws.amazon.com/bedrock/latest/userguide/inference-chat-completions.html
https://docs.aws.amazon.com/bedrock/latest/userguide/models-api-compatibility.html
https://docs.cloud.google.com/vertex-ai/generative-ai/docs/samples/generativeaionvertexai-gemini-chat-completions-non-streaming

### P1 progress — Azure identity and failover commit boundary slice 7

The first P1B implementation slice closes two prerequisites without declaring
the full authentication-resilience gate complete.

First, automatic provider failover now treats every retained model output/state
as a commit point. In addition to visible text and tool calls, reasoning,
reasoning blocks, and provider replay state now prohibit switching to another
provider after a partial response. Usage/model/diagnostic metadata that does not
become assistant history remains non-committing, so a provider can still fail
over safely before any model output/state has been exposed. This is required
before adding same-provider credential rotation; otherwise a reasoning-only
partial response could be silently mixed with a backup provider.

Second, Ash now has a first-class Azure OpenAI / Microsoft Foundry v1 route:

- the user owns the public Azure v1 resource/project endpoint and authentication
  mode; project config cannot redirect either;
- API-key mode uses the core OpenAI dependency and needs no Azure SDK;
- Entra/managed-identity mode uses the optional azure capability pack,
  azure-identity, and the official async bearer-token provider with
  https://ai.azure.com/.default;
- async Azure Identity transport is explicit through azure-core[aio], after a
  real optional-extra constructor smoke exposed that plain azure-identity alone
  does not install aiohttp;
- the provider owns and closes credentials it creates, setup fails closed on
  credential cleanup errors, and recent access tokens exist only in a bounded
  in-memory redaction window;
- isolated provider workers forward only API-key material in API-key mode and
  only Entra/workload/managed-identity environment in Entra mode;
- Azure model/deployment discovery remains non-authoritative, so readiness is
  established by a bounded real completion just like the other enterprise
  routes whose management inventory does not prove OpenAI-wire compatibility;
- capabilities remain conservative because Azure wire compatibility does not
  prove tools, vision, reasoning, or model limits for the selected deployment.

The complete affected Azure/failover/provider/config/setup/installer/loop gate
passes **695 tests**. The focused Azure/failover gate passes **57 tests**.
Ruff, targeted Mypy, pinned uv lock validation, git diff checks, a real
Azure-Identity async constructor/close smoke, and wheel/sdist metadata
verification are green. The built wheel publishes the azure extra with
azure-core[aio], azure-identity, and the compatible OpenAI range while keeping
those dependencies out of the base install.

At this checkpoint P1B still had the dynamic external-credential-helper portion
open. The following slices add ordered user-owned API-key references,
stickiness, bounded cooldowns, Retry-After-aware health, classified pre-output
rotation, and finally the bounded helper path. Existing ChatGPT multi-account
auth remains intact and unsupported private subscription credentials are not
borrowed.

Evidence was rechecked against Microsoft first-party Azure v1 documentation on
2026-10-02:
https://learn.microsoft.com/en-us/azure/ai-foundry/openai/api-version-lifecycle
https://learn.microsoft.com/en-us/azure/ai-services/reference/sdk-package-resources

### P1 progress — same-provider API-key resilience slice 8

P1B now has a production-grade static credential-rotation layer for API-key
routes without turning Ash into a second secret vault. User-owned
provider_api_key_envs stores only an ordered list of environment-variable
references for a provider. References are bounded, validated, deduplicated,
excluded from project config, and all must resolve before any child provider is
constructed. Raw key values remain in the process environment or private Ash
profile dotenv and are not written to TOML, SQLite, session history, runtime
events, or telemetry.

The registry nests a CredentialPoolProvider inside each model route and leaves
the existing FailoverProvider outside it. That gives the intended ordering:
same-provider credential recovery first, then model/provider fallback. The
public ProviderRegistry factory contract remains unchanged, so third-party
registrations are not silently opted into credential semantics they did not
declare.

The pool uses one shared provider-neutral failure classifier with the core
retry loop. Authentication failures (401/403), explicit billing/quota failures
and rate limits can rotate credentials only before retained model output/state.
Successful credentials become sticky. Authentication, billing and default
rate-limit cooldowns are bounded and session-local; provider Retry-After hints
are honored up to the safety ceiling. Request/format/model errors and ordinary
transient network/server failures do not rotate credentials and continue
through Ash's established retry/failover policy. If every credential is
cooling down, the pool emits a bounded retry hint instead of polling.

Replay safety is now consistent across all automatic recovery layers:
CredentialPoolProvider, FailoverProvider and the core request retry loop all
use the same retained-output/state commit predicate covering text, XML/native
tool output, reasoning, reasoning blocks and provider replay state. Metadata/
usage-only chunks remain safe to abandon before a retry.

Subprocess isolation is least-privilege for pools: only explicitly referenced
credential variables cross the worker boundary, while stale provider defaults
and unrelated secrets are omitted. Azure API-key pools additionally exclude
Entra identity variables. Secret-free request events and OpenTelemetry expose
only the active reference name, pool size and failure category. ash config
explain shows the validated reference names while continuing to mask actual
secret-bearing config fields.

The complete affected provider/runtime/config/CLI/observability gate passes
**859 tests**; focused credential/security/telemetry checks are also green with
Ruff and targeted Mypy. No
dependency or config-schema migration is required for this additive user-owned
field.

At this checkpoint P1B still had one deliberately separate capability open: a
bounded external credential helper for short-lived/vault/SSO-generated API
keys. Current comparator evidence showed this was materially useful: OpenClaw
resolves named auth/secret references and rotates profiles before model
fallback, while Claude Code supports apiKeyHelper for externally generated
credentials. The following slice closes that gap without accepting arbitrary
shell command strings.

Current comparator references rechecked on 2026-10-02:
https://docs.openclaw.ai/models
https://docs.openclaw.ai/gateway/config-secrets-env
https://code.claude.com/docs/en/settings

### P1 progress — dynamic credential helper slice 9

P1B is now closed locally. API-key routes can configure one user-owned dynamic
credential helper ahead of ordered static env profiles through
`provider_api_key_helpers`. The helper definition is excluded from
project-controlled config, bounded and validated, and deliberately stores no
credential value.

The execution boundary is narrower than a generic shell hook:

- helper commands are argv lists, never shell strings;
- the executable must be a bare host command resolved outside the active
  workspace or an explicit absolute executable outside the workspace;
- execution cwd is user-owned Ash state, not repository content;
- child environment starts from Ash's scrubbed baseline and adds only the
  helper's explicit env allowlist;
- helper authentication belongs in that env allowlist, not argv, because
  process arguments may be visible to the host OS;
- execution has bounded timeout/output and managed descendant cleanup;
- stderr/helper output is never copied into failure messages;
- stdout must be exactly one bounded non-whitespace UTF-8 credential line.

Helper credentials are cached only in memory for a bounded TTL. Registry
construction is lazy and never executes the helper. Normal capability refresh
reuses a healthy credential; TTL expiry refreshes it naturally. A pre-output
401/403 forces one helper refresh, after which a second auth failure advances
to ordered static env backups inside the same model request attempt. Helper
execution failures use the explicit `credential_source` classification and can
also advance to static backups. Once text, tool output, reasoning, reasoning
blocks or provider replay state has been retained, helper refresh/rotation is
forbidden by the same shared commit predicate used by request retry and model
failover.

Provider construction remains extension-safe: helper-backed and static
credential entries use the same Ash-owned credential factory and capability
resolver, while replacing or unregistering a built-in provider factory revokes
the private pool constructor rather than bypassing the extension. Isolated
workers forward only the helper env allowlist and explicit static pool
variables, not ambient default provider keys or unrelated cloud identity
material.

Secret lifetime and diagnostics are bounded. Successfully retired helper
provider objects are released after close, wrapper shutdown clears the helper
cache, `ash config explain` masks helper definitions, and runtime/OpenTelemetry
surfaces expose only secret-free profile IDs such as `helper:openai`, pool size
and failure category.

The complete affected provider/runtime/config/setup/CLI/observability/subagent/
automation gate passes **1,078 tests**. Focused helper, credential-pool,
security and telemetry gates are green with Ruff and targeted Mypy.

P1 remains open after P1B closure. The explicit remaining work is P1C/P1D/P1E:
provider-owned model/capability semantics where still unresolved, supported
local-runtime lifecycle plus real Ollama/LM Studio/vLLM conformance, and
adapter-level cancellation/stream-cleanup plus the minimum live service/runtime
evidence required to support final claims.

### P1 progress — OpenAI current-model transport semantics slice 10

The first P1C slice removed a transport/capability mismatch on first-party
OpenAI models. Ash previously inferred tools, vision, and reasoning from broad
OpenAI model-name substrings while the API-key route always used Chat
Completions. Current GPT-6 contracts make that unsafe: GPT-6 Astra and GPT-6.1
Sol require Responses for tool calling, and GPT-6 Sol/Luna restrict Chat
Completions function calling to `reasoning_effort=none`.

The first-party API-key route now selects the public Responses API for exact
current GPT-5.6/GPT-6 model IDs, sharing Ash's already verified stateless
Responses history/tool/reasoning replay semantics with ChatGPT-plan auth.
Current OpenAI capability declarations are exact and bounded at the model IDs
Ash has verified instead of using `gpt-*`/`o*` substring heuristics; unknown
OpenAI IDs fail conservative. An operator-overridden `OPENAI_API_BASE` remains
on the generic Chat Completions adapter and explicitly receives conservative
capabilities rather than inheriting first-party OpenAI semantics.

The Responses API-key path preserves `store=false`, streaming terminal
validation, canonical native calls, encrypted reasoning replay, configured
output limits, prompt-cache controls, and provider-reported cache read/write
usage. Non-default sampling temperature and unsupported 24-hour cache retention
fail clearly instead of being silently ignored. The offline picker now points
at the current GPT-6 Astra / GPT-6.1 Sol / GPT-6 Luna frontier while live model
discovery remains the provider-owned source of account-specific availability.

Evidence was rechecked against OpenAI's first-party model, GPT-6 migration,
reasoning, prompt-caching, and changelog documentation on 2026-10-02:
`https://developers.openai.com/api/docs/models`,
`https://developers.openai.com/api/docs/guides/latest-model`,
`https://developers.openai.com/api/docs/guides/reasoning`,
`https://developers.openai.com/api/docs/guides/prompt-caching`, and
`https://developers.openai.com/api/docs/changelog`.

P1C remains open for the remaining provider-owned discovery/capability
semantics; this slice deliberately does not advance P1D or P1E claims.

### P1 progress — Anthropic model-truth slice 11

The next P1C slice removed the same class of family-wide capability assumption
from Anthropic. Ash's offline Anthropic catalog now tracks the current Claude
Fable 5.1 / Opus 5.5 / Sonnet 5.5 / Haiku 4.5 lineup, fixes Sonnet 4.6's
documented 128K output ceiling, and uses exact capability declarations; unknown
Anthropic IDs no longer inherit tools or vision merely from the provider name.

For first-party Anthropic endpoints, runtime capability negotiation now uses
the Models API when available to resolve aliases plus provider-owned image,
thinking, context-window, and max-output metadata. Native client-tool support
stays conservative unless the resolved model is one of Ash's exact verified
Claude IDs because Anthropic's current Models API capability object does not
publish a generic client-tool-use flag. Operator-overridden Anthropic base URLs
start conservative instead of inheriting first-party model semantics.

Built-in pricing now covers the current four-model lineup and distinguishes
Anthropic's 5-minute cache-write price from the configured one-hour extended
retention price, while explicit user pricing remains authoritative. Evidence
was rechecked against Anthropic's first-party Models API, model overview, model
versioning, current model pages, and tool-use documentation on 2026-10-02.

P1C remains open for the remaining hosted-provider discovery/capability
semantics; this slice does not consume the separate P1D/P1E closure work.

### P1 progress — Google Gemini capability/replay slice 12

Google's OpenAI-compatible model list remains the availability/discovery
surface, but the first-party route now probes the selected model through
Google's native Models API for richer provider-owned input/output token limits
and thinking metadata. The native metadata request uses Google's
`x-goog-api-key` contract and the same bounded HTTPS/redaction protections as
other credentialed catalogs. Exact documented Gemini function-calling models
provide the offline tools/vision/reasoning floor; unknown IDs remain
conservative, and provider-owned metadata can narrow a conflicting claim.

This slice also closes a multi-step tool-loop correctness gap. Gemini 3
requires thought signatures to be returned during function calling, including
through Google's OpenAI compatibility layer. Ash now captures
`tool_calls[].extra_content.google.thought_signature`, seals it in durable
provider replay state, and restores it onto the matching assistant tool call
before the next request. Missing required Gemini 3 replay state fails locally
with a clear error rather than reaching Google as a known-invalid request.
Operator-overridden Google endpoints remain conservative and do not inherit
this first-party protocol requirement merely from the provider name.

Evidence was rechecked on 2026-10-02 against Google's first-party Models API,
Gemini model overview, function-calling guide, thought-signature guide, token
guide, image-understanding guide, and OpenAI-compatibility documentation:
`https://ai.google.dev/api/models`,
`https://ai.google.dev/gemini-api/docs/models`,
`https://ai.google.dev/gemini-api/docs/function-calling`,
`https://ai.google.dev/gemini-api/docs/generate-content/thought-signatures`,
`https://ai.google.dev/gemini-api/docs/tokens`,
`https://ai.google.dev/gemini-api/docs/image-understanding`, and
`https://ai.google.dev/gemini-api/docs/openai`.

P1C remains open for the remaining hosted-provider capability/usage/cache and
model-switch semantics; P1D/P1E remain separate finish gates.

### P1 progress — Vertex Gemini capability/replay slice 13

The enterprise Vertex route previously treated every deployment/model ID as
capability-unknown, which was correct for arbitrary publisher IDs but too
conservative for Google's own documented Gemini Chat Completions models. Ash
now gives exact verified `google/gemini-*` IDs their documented tools, vision,
and reasoning floor while leaving unknown/non-Google Vertex model IDs
conservative. Gemini 3.8 Flash additionally carries Vertex's documented
1,048,576-token context and 65,536-token output limits.

Vertex Gemini tool turns now share the same bounded thought-signature replay
implementation as the direct Google route. The reusable helper captures the
OpenAI-compatible `extra_content.google.thought_signature`, seals it before
persistence, restores it on the matching assistant tool call, and fails locally
when a required Gemini 3 signature cannot be recovered. Direct Gemini state is
sealed as `google` and Vertex state as `vertex`, preventing cross-route replay.
Unknown Vertex models do not initialize this replay machinery.

Evidence was rechecked on 2026-10-02 against Google Cloud's Gemini 3.8 Flash
model page, Vertex OpenAI function-calling sample, OpenAI compatibility guide,
and thought-signature documentation. Gemini 3.8 Flash is documented with Chat
Completions, multimodal input, thinking, function calling, a 1,048,576-token
context window, and 65,536 maximum output tokens; Gemini 3 requires prior
function-call thought signatures to be returned or the provider rejects the
request.

At the slice-13 checkpoint, P1C still had the final hosted-provider
capability/usage/cache audit open. Azure deployment IDs and Bedrock
model/profile IDs remained conservative because provider-owned evidence could
not identify their runtime capabilities safely; the following slice closes
P1C without weakening that boundary.

### P1 progress — hosted capability closure and Azure usage slice 14

The final P1C audit rechecked every hosted route against the bounded finish
condition instead of expanding the provider list again. Direct Anthropic,
OpenAI, Google Gemini, DeepSeek, and Groq routes now have exact current
first-party semantics where the provider contract supports them. Vertex Gemini
uses exact documented Google model semantics. OpenRouter, Hugging Face, Vercel
AI Gateway, Mistral, xAI, Together, Fireworks, Cerebras, and NVIDIA remain
catalog-driven and conservative when provider metadata is absent or
contradictory. Azure deployment IDs and Bedrock model/profile IDs intentionally
remain capability-unknown because their names/inventory do not prove the
serving model's OpenAI-wire feature set.

The audit found one remaining usage defect: Azure's GA v1 Chat Completions
contract supports `stream_options.include_usage`, but Ash inherited the generic
custom-base default that omitted it. Azure now requests the authoritative
trailing usage chunk and normalizes prompt, completion, and cached-input counts
through the same terminal-tail path already used by other OpenAI-compatible
providers. Missing provider usage elsewhere remains explicitly estimated rather
than presented as authoritative.

Prompt-cache behavior is now truthful rather than artificially uniform:
Anthropic and current first-party OpenAI routes expose their supported cache
controls and provider-reported read/write usage; DeepSeek and Groq preserve
their automatic cache-hit accounting; Gemini's implicit caching remains
provider-managed rather than receiving invented OpenAI cache controls; routes
without a verified cache contract are left untouched. Core terminal semantics
already reject output after a terminal chunk while accepting a compatible
usage-only terminal tail, and runtime model switching re-runs dynamic
capability negotiation before the next turn with provider retirement and
rollback coverage.

Azure usage evidence was rechecked against Microsoft's current first-party v1
Chat Completions reference on 2026-10-02:
`https://learn.microsoft.com/en-us/rest/api/aifoundry/azureopenai/chat`.
Google caching behavior was rechecked against current Gemini API and Google
Cloud context-caching documentation on the same date.

`P1C_MODEL_CAPABILITY_TRUTH = CLOSED`. The finite P1 roadmap now advances to
P1D local-runtime parity; live credentialed/provider conformance remains P1E
and does not block this hosted-model semantic closure.

### P1 progress — local-runtime ownership and cancellation slice 15

P1D starts from an explicit lifecycle decision rather than copying a competitor
surface. Ollama, LM Studio/llmster, and vLLM already own installation, daemon,
model-download/load, and serving lifecycle through their supported tools. Ash
therefore treats those runtimes as separately managed services and owns the
integration contract: safe loopback/default endpoints, model discovery,
capability negotiation, readiness guidance, streaming, cancellation, agent
tool semantics, and cleanup. This matches the useful comparator pattern where
separately managed Ollama/LM Studio remain external while a harness-managed
server is reserved for a backend the harness itself installs.

The first implementation gap in that contract was cancellation/resource
cleanup. LM Studio and vLLM use Ash's OpenAI-wire adapter, but an outer provider
generator could be cancelled after yielding a chunk without deterministically
closing the inner OpenAI SDK stream. Ash now has one bounded stream-lease helper
that closes SDK streams on EOF, error, or cancellation while preserving the
primary exception. OpenAI Chat Completions, current Responses, DeepSeek, and
Groq use the same primitive. The core loop also owns each provider-stream lease
explicitly and closes it before retry, successful finalization, or cancellation,
so local server connections are not left to garbage-collection timing.

Setup recovery is now runtime-specific: LM Studio points to `lms server start`
plus `lms load <model>`/JIT loading, while vLLM points to `vllm serve <model>`
and its `/v1/models` readiness boundary. Ollama already had its specific
`ollama serve` / `ollama pull` path.

Evidence was rechecked on 2026-10-02 against Ollama's CLI reference, LM Studio's
`lms`/headless documentation, vLLM's OpenAI-compatible server/serve docs, and
OpenClaw's current local-model guidance. P1D remains open for realistic local
coding-turn conformance and any concrete readiness/capability defects those
journeys expose; P1E remains the separate live-service claim gate.

### P1 progress — local coding-turn closure slice 16

The remaining P1D gap was the difference between protocol-unit coverage and a
real Ash user journey. Fresh-process deterministic E2E now exercises every
supported local route through discovery/capability negotiation, streamed
inference, tool execution, continuation, and an actual workspace mutation:

- **Ollama** probes `/api/show`, negotiates declared native tools/context, emits
  a native `/api/chat` `write_file` call, receives the tool result on the next
  request, and completes the turn.
- **LM Studio** uses native `/api/v1/models` capability metadata to prove tool
  training, sends the OpenAI-compatible native tool schema, performs the same
  file edit, and completes after canonical tool-result replay.
- **vLLM** exposes its served context through `/v1/models` but does not prove
  auto-tool/parser configuration. The fresh-process request therefore contains
  no native `tools` field; Ash's text/XML fallback performs the same file edit
  and completes safely.

These journeys complement the existing bounded catalog/readiness tests,
Ollama streaming/usage/thinking tests, LM Studio loaded-context/capability
parsing, vLLM conservative tool negotiation, and the cancellation/resource
cleanup slice immediately above. Runtime installation, daemon/model lifecycle,
and hardware fit remain intentionally runtime-owned.

`P1D_LOCAL_RUNTIME_PARITY = CLOSED`. This is not a claim that real Ollama, LM
Studio, and vLLM binaries were exercised on the current host: none are installed
or listening here at this checkpoint. P1E closes below with that limitation
preserved explicitly rather than promoting deterministic local-runtime evidence
to a live-runtime claim.

### P1 progress — live-conformance and provider/model closure slice 17

P1E closes on scoped external evidence, not on the impossible standard that
every supported vendor/model/runtime combination must be live-tested on one
host. Claims that materially depend on live external behavior remain labeled by
their actual evidence level.

On 2026-10-03, Ash's existing user-owned ChatGPT-plan registration remained
refreshable and plan-enabled after the P1 stream/cancellation refactors. Live
model discovery returned the current selectable account catalog including
`gpt-6-astra`. A bounded `ash providers test openai/gpt-6-astra` then verified
authoritative model discovery, selected-model availability, and a real
Responses completion. A separate isolated temporary-workspace turn exercised
the current native-tool path end to end: GPT-6 Astra called `write_file`, Ash
executed the edit, replayed the canonical tool result, received the exact final
response, and recorded provider-authoritative token usage. The temporary trust
entry/workspace was removed immediately after the run.

That current OpenAI evidence complements the earlier bounded real OpenRouter
service journey, which independently proved live catalog discovery,
provider-reported usage, and a coding workflow that edited and externally
tested a project using an ephemeral credential that Ash did not persist. No
ambient API keys for the other cloud providers and no Ollama/LM Studio/vLLM
binaries were available at this checkpoint, so Ash does **not** relabel those
routes as live-verified. Their deterministic protocol/fresh-process evidence
and the table's qualified `Partial` status remain the truthful boundary.

The current comparator pass rechecked OpenClaw and Hermes provider/local-model
surfaces. Both now offer managed llama.cpp-style local runtimes while also
supporting externally managed local servers; OpenClaw explicitly keeps LM
Studio and Ollama as separately managed options, and Hermes accepts existing
llama-server/custom OpenAI-compatible endpoints. Ash's decision to leave
Ollama, LM Studio, and vLLM lifecycle runtime-owned is therefore a deliberate
product boundary, not an unnoticed provider/model parity defect. No current
comparator evidence exposed a material provider/model user need that should
keep this finite gate open.

Current comparator references rechecked on 2026-10-03:
`https://docs.openclaw.ai/gateway/local-models`,
`https://docs.openclaw.ai/plugins/llama-cpp`,
`https://hermes-agent.nousresearch.com/docs/user-guide/local-models`, and
`https://hermes-agent.nousresearch.com/docs/integrations/providers/`.

`P1E_LIVE_CONFORMANCE = CLOSED` and `P1_PROVIDER_MODEL_PARITY = CLOSED`.
Qualified provider/runtime rows remain evidence boundaries, not hidden claims
that every external service/version has been exercised. The active finite
roadmap advances to P2 agent/workspace parity.

### P2 finish flags

These are the bounded stop conditions for agent/workspace parity. Do not turn
P2 into an open-ended inventory of every multi-agent pattern another harness
can express.

- `P2A_DELEGATION_DELIVERY = CLOSED`
- `P2B_DURABLE_BACKGROUND_RECOVERY = CLOSED`
- `P2C_WORKTREE_WORKSPACE_ISOLATION = CLOSED`
- `P2D_ADAPTIVE_ORCHESTRATION = CLOSED`
- `P2E_REMOTE_MULTIWORKSPACE_CONFORMANCE = CLOSED`
- `P2_AGENT_WORKSPACE_PARITY = CLOSED`

P2 closes when focused child work can be delegated with bounded context/tools,
foreground and background results return to the owning workflow safely, durable
work has honest recovery/steering/stop semantics, parallel edits are isolated
and reviewable, adaptive decomposition is either supported or deliberately
replaced by a stronger bounded orchestration contract, and remote/multi-workspace
claims are backed by current evidence. Presentation features alone do not keep
the gate open when the underlying workflow is already accessible through CLI,
SDK, ACP/A2A, or persisted status/event surfaces.

### P2 progress — durable background completion delivery slice 1

Ash already persisted subagent reports to a workspace-scoped SQLite lead inbox,
but background completion stopped one layer too early: the active parent session
did not consume those reports automatically. A user or host had to inspect
`/agents`, the top-level agent CLI, or SDK state manually before the parent model
could act on completed background work. Current OpenClaw and Hermes background
delegation both return completions to the requester, so this was a material
workflow gap rather than cosmetic monitoring.

Background reports now carry explicit durable delivery metadata, including the
originating task and graph identity. Foreground reports are acknowledged as soon
as their ordinary `spawn_agent`/delegation tool result returns, preventing
already-consumed reports from accumulating in the lead inbox. Background
reports remain pending until the parent loop reaches a safe model boundary. The
loop then persists a bounded completion notice into session history **before**
acknowledging the IPC row, giving the handoff at-least-once failure semantics
instead of losing a completion on a crash between coordination and history
stores.

Worker-controlled task/summary text is redacted, size-bounded, JSON-quoted, and
wrapped as explicitly untrusted evidence in a user-role history message. It is
not promoted to system instructions. No extra model turn is started merely
because a worker finishes: completions join the next already-running model
iteration or the next user turn, avoiding surprise cost and runaway background
chaining. The in-memory session recognizes a persisted IPC message ID so an
acknowledgement failure cannot duplicate the report repeatedly within the same
turn.

Current comparator evidence rechecked on 2026-10-03: OpenClaw subagents run as
tracked background tasks and announce results back to their requester; Hermes
background delegation similarly returns handles immediately and routes final
results back to the owning session. OpenAI's current managed multi-agent harness
also exposes explicit spawn/message/wait/interrupt/list semantics for a live
agent tree. The parent-context delivery path, ordinary delegation DAGs, and
persisted agent CLI/API surfaces pass together, so
`P2A_DELEGATION_DELIVERY = CLOSED`.

### P2 progress — recovery, isolation, and adaptive orchestration closure slice 2

P2B and P2C were revalidated as production behaviors rather than inferred from
their implementations. Focused recovery tests prove renewable leases,
side-effect replay fencing, restart dispatch, attempt-scoped durable approvals,
live steering, persisted stop, active graph cancellation, and single-winner
approval resolution. Focused worktree tests prove clean-lead admission, managed
branch/commit identity, dependency-artifact handoff, conflict-safe application,
deterministic cleanup, stop cleanup, explicit discard, and the requirement to
apply isolated work before report-based continuation. These gates close
`P2B_DURABLE_BACKGROUND_RECOVERY` and
`P2C_WORKTREE_WORKSPACE_ISOLATION`.

The remaining comparator difference was adaptive hierarchy. Ash's root-owned
atomic DAG was safer than unconstrained recursive spawning but could not expand
work when a long-running child discovered a new bounded subproblem. Current
OpenClaw exposes depth-capped nested subagents; Hermes keeps delegation flat by
default but supports opt-in orchestrator children; OpenAI's current multi-agent
runtime likewise models live agent trees. Ash now adopts the useful capability
without adopting unrestricted recursion:

- direct children remain leaves by default (`agent_max_spawn_depth = 1`);
- nesting is an explicit user-owned opt-in with a maximum depth of five and a
  separate direct-child limit;
- only the dedicated `orchestrator` role receives `delegate_agents`; leaf
  workers never receive recursive `spawn_agent`;
- orchestrators are shared-workspace coordinators, not isolated editors, and
  nested graphs must complete synchronously before the orchestrator returns;
- descendant tasks carry durable `parent_task_id` lineage plus explicit spawn
  depth, use the same global concurrency/token/time/cost and permission
  boundaries, and cannot override their owning lineage;
- cancellation traverses both dependency edges and parent-child lineage, so a
  stopped owner cannot leave descendant work running;
- the same contract passes through Ash's real subprocess worker boundary,
  including explicit approval brokerage and provider reconstruction.

The new depth/child limits stay user-owned: repository project configuration
cannot raise them. A custom OpenAI-compatible subprocess regression enables
native tools only through Ash's existing exact per-model capability declaration;
an earlier loopback attempt using an overridden OpenAI endpoint correctly stayed
conservative and was not weakened for the test. With in-process and subprocess
nested journeys, depth/child admission, and lineage cancellation green,
`P2D_ADAPTIVE_ORCHESTRATION = CLOSED`.

### P2 progress — remote and multi-workspace closure slice 3

P2E keeps Ash's coding-workspace boundary explicit instead of copying a gateway
persona model. One Ash runtime/client owns one immutable workspace root;
concurrent independent roots use independent clients/processes, same-repository
parallel edits use managed Git worktrees, and independent remote agents use the
official A2A path. Current OpenClaw can multiplex long-lived personas with
separate workspaces and channel bindings inside one gateway, while Hermes
primarily scopes a session to its launch directory or remote terminal backend.
For Ash's terminal-first coding mission, channel/persona routing is an
interfaces/anywhere-access question for P5, not an agent/workspace blocker.

Focused P2E conformance proves the official A2A client stream/resume journey,
durable remote-context restart recovery and endpoint-rebinding refusal, remote
cancellation of an active Ash turn, workspace-scoped A2A task state, SDK agent
state isolation, cross-workspace session-resume refusal, workspace-namespaced
agent identity/IPC/sprints, and cross-workspace approval refusal. Therefore
`P2E_REMOTE_MULTIWORKSPACE_CONFORMANCE = CLOSED` and
`P2_AGENT_WORKSPACE_PARITY = CLOSED`.

Comparator references rechecked on 2026-10-03:
`https://docs.openclaw.ai/tools/subagents/nesting`,
`https://docs.openclaw.ai/tools/subagents/operations`,
`https://docs.openclaw.ai/concepts/multi-agent/index.html`,
`https://hermes-agent.nousresearch.com/docs/user-guide/features/delegation`,
`https://hermes-agent.nousresearch.com/docs/user-guide/configuration`,
`https://hermes-agent.nousresearch.com/docs/user-guide/git-worktrees`, and
`https://developers.openai.com/api/docs/guides/responses-multi-agent`.

All five bounded P2 finish flags are closed. The active roadmap advances to P3
web/computer interaction parity.

### P3 finish flags

P3 is intentionally bounded around interaction workflows a coding harness can
justify. It is not a requirement to absorb every remote-desktop or general
assistant surface exposed by gateway products.

- `P3A_WEB_RETRIEVAL = CLOSED`
- `P3B_BROWSER_INTERACTION = CLOSED`
- `P3C_SIGNED_IN_BROWSER = CLOSED`
- `P3D_REMOTE_BROWSER_OPERATION = CLOSED`
- `P3E_DESKTOP_COMPUTER_USE = CLOSED`
- `P3F_INTERACTION_CONFORMANCE = CLOSED`
- `P3_WEB_COMPUTER_PARITY = CLOSED`

P3 closes when public-web research/fetch is dependable and appropriately
bounded; browser interaction can complete realistic modern web-app/test flows;
authenticated browser state has an explicit safe user-consent story; local vs
remote browser ownership is a deliberate product decision; general desktop
computer use is either implemented for a concrete coding workflow or rejected
for a defensible scope/security reason; and external-behavior claims have
realistic conformance evidence plus a current comparator pass.

### P3A closure — guarded public web retrieval

P3A is CLOSED. Ash keeps the public-web surface intentionally small:
`web_search` provides normalized live search and `web_fetch` retrieves one
public HTTP(S) resource. Search supports explicit/auto Brave and Tavily
selection, bounded results and fields, freshness filters, allowed-domain
filtering, provider provenance/citations, credential redaction, provider
fallback on backend failures, and user-owned setup/doctor/config controls.
Fetch remains keyless and enforces scheme/credential checks, public-host DNS
validation, DNS-result pinning against rebinding, redirect revalidation,
allowed domains, response-size/content-type bounds, bounded model output, and
sanitized citation URLs.

The closure audit fixed two material production gaps. Search-provider API calls
now use the same public-address DNS validation/pinning boundary as fetch and
ignore ambient HTTP proxy configuration by default, so provider credentials are
not sent through a weaker network path. Direct fetch likewise ignores ambient
proxy configuration and now uses a browser-like User-Agent plus
`Accept-Language`. HTML extraction no longer behaves as a raw tag stripper:
it suppresses document head/script/style/template/SVG and common site chrome,
prefers visible `main`/`article` content when present, and falls back to
bounded body text for pages without semantic main content. Invalid or negative
`Content-Length` values fail closed. Search also normalizes nullable provider
fields and disables Brave display-text decorations.

The current Brave Web Search contract still uses
`/res/v1/web/search`, `X-Subscription-Token`, `pd/pw/pm/py` freshness,
and the optional `text_decorations` flag. Tavily still uses
`POST https://api.tavily.com/search`, Bearer authentication,
`max_results`, and `time_range`. Ash retains its own conservative
500-character query limit even though Brave currently accepts a larger web
query; Tavily's current reference does not require Ash to lower that bound.

OpenClaw and Hermes expose many additional search backends, including
unofficial/key-free DuckDuckGo paths and self-hosted SearXNG. That provider
breadth is useful but is not a P3A closure requirement for Ash core: adding an
unofficial scraper would create a brittle production dependency, while
self-hosting/search-plugin breadth can be added later through a deliberate
provider/plugin contract. Ash's core contract is configured live search plus a
keyless guarded fetch path, with the browser available for JS-heavy or
authenticated pages.

P3A closure evidence: 38/38 focused `web_fetch`/`web_search` tests, 6/6
setup/doctor/config/runtime/permission wiring tests, Ruff clean, targeted Mypy
clean, and `git diff --check` clean.

Comparator/provider references rechecked on 2026-10-03:
`https://docs.openclaw.ai/tools/web`,
`https://docs.openclaw.ai/tools/web-fetch`,
`https://hermes-agent.nousresearch.com/docs/user-guide/features/web-search/`,
`https://api-dashboard.search.brave.com/api-reference/web/search/get`, and
`https://docs.tavily.com/documentation/api-reference/endpoint/search`.

### P3 progress — browser interaction audit slice 1

Ash enters P3 with a substantial browser baseline rather than a blank computer
tool: guarded public `web_search`/`web_fetch`; an isolated Playwright Chromium
session; accessibility snapshots with stable per-tab refs; explicit tab
open/focus/close; navigate/click/type/scroll/back; bounded screenshots;
workspace-scoped upload/download; opt-in private persistent profiles; and
loopback-only CDP attachment that creates an Ash-owned policy context instead
of taking ownership of the source browser. Real Chromium E2E already covers
snapshot/fill/click, popup tabs, uploads, network-policy enforcement, CDP
attachment, storage-state reuse, runtime attach/disconnect, and source-browser
survival.

The current comparator pass nevertheless confirms a material action-surface
gap. OpenClaw's current browser control includes keyboard press, hover, drag,
select, richer waits/dialog handling, batching, and optional evaluation; Hermes'
default Browser Use path lets the agent compose browser operations in code;
OpenAI's current computer-use guidance likewise recommends persistent
Playwright/code execution for complex browser interactions while retaining a
structured action alternative. Ash does not need unrestricted page JavaScript
to close the basic workflow gap, but modern forms, drag/drop UIs, keyboard-only
controls, hover menus, select elements, and asynchronous app states require more
than click/type/scroll.

The first P3B slice therefore adds bounded structured operations: keyboard
press, hover, select, drag, and explicit waits. The second slice adds explicit
modal-state handling for action-triggered alert/confirm/prompt dialogs. A
triggering browser action can now return the pending dialog instead of hanging;
other browser actions fail closed while the modal is open; `browser_dialog`
can accept, dismiss, or answer a prompt; chained dialogs remain explicit; and
the blocked Playwright action resumes before Ash returns a fresh snapshot.
`browser_dialog` remains side-effecting and approval-gated, and prompt text is
treated as a sensitive tool argument.

The final bounded frame-actionability slice closes the remaining material
interaction gap without changing Ash's public ref grammar. Snapshots now
traverse up to 32 visible frames, share the existing 150-element interaction
budget across the page and frames, include bounded/redacted frame ARIA context,
redact password values inside frames, and map each opaque snapshot-scoped ref
internally to the exact Playwright page/frame that produced it. Hidden-frame
controls are excluded and stale/detached frame refs fail closed. Nested-frame
ancestry is handled internally instead of exposing brittle frame-index paths in
the model-facing tool contract.

P3B is CLOSED. The final closure gate passes 59/59 browser unit tests and
10/10 complete real-Chromium browser E2E tests, with Ruff, targeted Mypy, and
`git diff --check` clean. The E2E gate covers top-level form actions, bounded
keyboard/hover/select/drag/wait primitives, explicit chained dialog handling,
visible iframe discovery/action with hidden-frame exclusion and password
redaction, popup/tab control, upload/download/network-policy behavior, CDP
attachment/storage-state reuse, runtime attach/disconnect, and source-browser
survival.

Arbitrary page evaluation and batch execution are not P3B closure requirements.
Current OpenClaw and Hermes expose those escape hatches, and OpenAI recommends
code execution for some computer-use integrations, but Ash already has a strong
structured interaction surface. Unrestricted evaluation would widen access to
authenticated DOM/storage/network state, while batching would compress the
existing per-action approval and fresh-ref boundaries. Keep both out of Ash core
unless a concrete coding workflow later justifies a separately designed safety
contract.

Comparator references rechecked on 2026-10-03:
`https://docs.openclaw.ai/tools/browser-control`,
`https://hermes-agent.nousresearch.com/docs/user-guide/features/browser/`, and
`https://developers.openai.com/api/docs/guides/tools-computer-use`.

### P3C closure — explicit signed-in browser consent

P3C is CLOSED. Ash now has two deliberate authenticated-browser paths, both
off by default and both user-owned rather than project-configurable:

- **Ash-owned persistent profile.** `browser_persistent_profile=true` uses a
  private Chromium user-data directory under Ash's local state. The default
  remains ephemeral. Users who need to sign in manually can combine the
  persistent profile with headed mode and complete login themselves in the
  visible browser; model-facing `browser_type` still refuses password fields.
  Real Chromium E2E proves a persistent auth cookie survives an Ash browser
  restart.
- **Existing-browser state import.** Loopback-only CDP attachment still never
  takes direct ownership of the source browser's tabs. Read-only
  `/browser inspect` inventories bounded/redacted tab metadata without reading
  storage. Auth-state reuse requires the explicit `--reuse-storage-state`
  action or equivalent user-owned config **and** a non-empty user-owned
  `allowed_web_domains` allowlist. Ash filters the source state before creating
  its isolated context: only cookies whose cookie domain matches that allowlist
  and localStorage for matching HTTP(S) origins cross the boundary. Unrelated
  cookies/origins are dropped, and extra storage categories such as IndexedDB
  or passkey/private-key credential state are not copied. The same domain
  allowlist also governs Ash browser network access, keeping credential scope
  aligned with navigation scope.

Consent is reversible. `/browser reset-profile` safely closes an active
Ash-owned persistent browser if necessary and deletes only Ash's anchored
`browser-profile` directory; subsequent browser use starts fresh. It does not
modify the source browser used for CDP state import. Real Chromium E2E proves
profile persistence and reset, scoped source-cookie import, source-browser
survival, and runtime attach/disconnect. The CLI reports whether storage-state
reuse is enabled and the exact configured domain scope.

This is intentionally narrower than OpenClaw's direct existing-session/extension
control and Hermes' whole-profile snapshot option. Current OpenClaw guidance
explicitly treats signed-in profiles as sensitive state and prefers a dedicated
agent profile by default; its manual-login guidance recommends that the user,
not the model, perform login in that profile. Hermes likewise labels real-profile
browsing a consent-gated convenience rather than an isolation boundary.
Playwright warns that stored authentication state can contain impersonation-
capable cookies/tokens. Ash therefore keeps direct personal-tab takeover and
whole-profile copying out of the P3C contract: existing login reuse crosses into
an Ash-owned policy context only through an explicit, domain-scoped state-copy
boundary.

P3C closure evidence: 70/70 focused signed-in browser/config/runtime/CLI unit
tests, 11/11 complete real-Chromium browser E2E tests, Ruff clean, targeted
Mypy clean, and `git diff --check` clean.

Comparator references rechecked on 2026-10-03:
`https://docs.openclaw.ai/tools/browser/profiles`,
`https://docs.openclaw.ai/tools/browser-login`,
`https://docs.openclaw.ai/gateway/security/browser-control`,
`https://hermes-agent.nousresearch.com/docs/user-guide/features/browser/`, and
`https://playwright.dev/docs/auth`.

### P3D closure — remote ownership stays at the Ash runtime boundary

P3D is CLOSED by an explicit product/security decision: Ash does not add a
browser-specific cross-machine relay, remote-CDP exception, or third-party cloud
browser backend to core. When a browser must run on another machine or VM, run
the Ash runtime on that host and reach Ash through its existing integration
surfaces. The browser remains local to that Ash runtime, so the same
loopback-CDP, domain/network, signed-in-state, permission, cleanup, and audit
boundaries apply instead of being reimplemented in a second control plane.

This is a deliberate difference from gateway-oriented systems. Current OpenClaw
can proxy browser actions to a paired node host and can attach directly to
remote CDP endpoints; its own security guidance says remote browser control is
effectively operator access to everything the selected profile can reach and
recommends keeping those control paths on trusted private networks. Hermes can
route browser tools to Browser Use, Browserbase, Firecrawl, or a hosted Nous
gateway, which is useful for managed anti-bot/cloud execution but introduces a
separate provider, credential, billing, data-boundary, and lifecycle surface.
OpenAI's computer-use guidance instead treats the browser/desktop as an
environment supplied by the application (or by OpenAI's separate hosted
environment) and explicitly allows applications to keep their own UI-tool
integration.

Ash's remote-runtime choices already cover the coding-harness use case:

- ACP runs a canonical Ash runtime on the browser host and carries explicit
  editor permission requests back to the connected client.
- The Python SDK constructs that same canonical runtime and lets an embedding
  supply an approval callback.
- Authenticated HTTP/SSE and A2A expose remote Ash turns with bounded admission,
  authentication, and TLS requirements for non-loopback serving. They remain
  general headless/agent transports rather than privileged browser-control APIs;
  browser actions receive no special approval bypass through those transports.

Direct remote CDP stays rejected even when the URL uses HTTPS/WSS: Ash accepts
only loopback CDP endpoints. That is intentional. It prevents a browser-control
credential/session boundary from silently becoming a network-access boundary
and avoids duplicating TLS/authentication, profile routing, reconnection,
multi-tenant isolation, and consequential-action approval semantics that the
existing remote Ash protocols already own. A deployment that needs a cloud
browser can place Ash beside that browser in the same trusted runtime/VM, or a
future provider/plugin can add a narrowly scoped backend when a concrete coding
workflow justifies the additional trust boundary.

P3D closure evidence: 11/11 targeted tests covering loopback-only CDP, HTTP and
A2A remote opt-in/TLS/token boundaries, ACP permission mediation, and canonical
SDK browser-policy propagation. No browser implementation change was required;
the only regression addition asserts that SDK-built runtimes propagate the
configured browser domain policy alongside web-fetch policy.

Comparator references rechecked on 2026-10-03:
`https://docs.openclaw.ai/tools/browser/remote`,
`https://docs.openclaw.ai/gateway/security/browser-control`,
`https://hermes-agent.nousresearch.com/docs/user-guide/features/browser/`, and
`https://developers.openai.com/api/docs/guides/tools-computer-use`.

### P3E closure — general desktop control stays out of Ash core

P3E is CLOSED by an explicit coding-harness scope/security decision. Ash does
not add a first-class general desktop `computer` tool to core at this phase.
The concrete coding workflows that justify first-party interaction are already
covered by stronger, more inspectable primitives: workspace files and patches,
shell/process execution, Git, LSP, browser automation, screenshots for browser
state, and remote Ash runtimes. Native GUI-only automation remains a possible
future plugin/provider capability when a specific engineering workflow proves
that those primitives are insufficient; it is not accepted merely for generic
assistant feature parity.

Current comparator behavior supports that distinction rather than contradicting
it. OpenClaw now has substantial desktop Computer Use, including screenshots,
pointer/keyboard actions, accessibility-aware window/element operations, paired
machines, and managed desktops. However its documented **coding** tool profile
excludes `computer` unless the operator explicitly adds it. OpenClaw's Linux
computer-control path also remains experimental in its current release.
Hermes similarly provides a cross-platform `computer_use` driver, but its own
guidance says to reserve that surface for native applications, browser chrome,
permission prompts, and other non-DOM UI; for web-only tasks it recommends the
separate browser toolset because it avoids desktop/accessibility/input-driver
overhead. OpenAI's current computer-use guidance requires the application to
provide and secure the desktop/browser environment, explicitly allows existing
function/MCP UI tools to remain in place, and recommends isolated environments,
allowlists, consequential-action confirmation, bounded execution, and result
verification.

Those requirements would make a production desktop subsystem materially larger
than “add click/type”: Ash would need supported display/session discovery,
screen capture, accessibility trees, coordinate/frame freshness, input
injection, application/window identity, cancellation, user takeover, sensitive
input rules, OS permission/readiness diagnostics, headed/headless ownership,
and consistent Linux/macOS behavior. Introducing that trust surface without a
specific coding workflow would conflict with Ash's minimal-complexity and
least-authority goals.

Ash also fails closed against accidental shell-based desktop authority. The
default command environment does not forward `DISPLAY`, `WAYLAND_DISPLAY`,
`XAUTHORITY`, or `DBUS_SESSION_BUS_ADDRESS`; foreground and managed
background commands share that scrubbed environment path. A user can
deliberately forward such variables through the existing user-owned
`command_env_allowlist`, but project configuration cannot enable that field.
That remains an explicit shell escape hatch under the normal command
permission/sandbox model, not an Ash-managed desktop-control capability.

P3E closure evidence: 25/25 targeted command/background-process/config tests
pass, including a new real-subprocess regression proving desktop-session
authority is absent by default and appears only after explicit environment
opt-in, plus the project-config ownership check proving repositories cannot set
`command_env_allowlist`. Ruff and `git diff --check` are clean.

Comparator references rechecked on 2026-10-03:
`https://docs.openclaw.ai/nodes/computer-use`,
`https://docs.openclaw.ai/releases/2026.8.1/browser-and-computer-use`,
`https://hermes-agent.nousresearch.com/docs/user-guide/features/computer-use`,
`https://hermes-agent.nousresearch.com/docs/user-guide/skills/bundled/autonomous-ai-agents/autonomous-ai-agents-computer-use`,
and `https://developers.openai.com/api/docs/guides/tools-computer-use`.

### P3F closure — integrated interaction conformance

P3F and the parent P3 phase are CLOSED. The final comparator pass did not reopen
the deliberately rejected remote-browser or general-desktop surfaces, but it
did identify one material browser-level gap that the earlier ref-oriented audit
had missed: visual-only web controls such as canvas content can have no
actionable accessibility/DOM ref. Current OpenClaw retains `click-coords` for
exactly that fallback, Hermes' browser execution can use Playwright mouse
coordinates, and OpenAI's computer-use action model includes coordinate clicks.

Ash now exposes a narrowly bounded `browser_click_at` fallback rather than a
general page-evaluation escape hatch. The tool requires viewport coordinates
plus the SHA-256 emitted by a specific `browser_screenshot`. Immediately before
acting, Ash re-captures the current viewport and compares its SHA-256 with the
caller-supplied value; any changed pixels make the screenshot stale and the
action fails closed. Coordinates must also fall inside the current Ash-owned
viewport. The click then runs through the existing dialog-aware action path,
normal permission policy, page-settle behavior, and fresh bounded snapshot.
Ref-based `browser_click` remains the preferred operation whenever an
actionable ref exists.

This preserves the earlier safety/product decisions. Ash still does not expose
unrestricted page evaluation or browser action batching merely for parity; it
does not attach directly to remote CDP endpoints; authenticated state remains
Ash-owned or explicitly domain-scoped; and a general desktop-control subsystem
remains outside core. The current OpenAI guidance explicitly permits
application-defined function/MCP UI tools and emphasizes isolated environments,
site/action allowlists, confirmation for consequential actions, bounded
execution, and verification. Ash's structured tools, network policy,
side-effect approval classification, fresh-ref/screenshot boundaries, bounded
timeouts/output, and post-action snapshots fit that contract without importing
the broader computer-use surface.

Final deterministic conformance on this checkout passes 105/105 focused
browser/web unit tests, six browser config/runtime/SDK ownership checks, and
12/12 complete real-Chromium E2E tests. The Chromium suite covers accessible
form interaction, keyboard/hover/select/drag/waits, dialogs, visible iframes,
popup/tab ownership, upload, network/redirect/subresource blocking, Ash-owned
persistent auth and reset, domain-scoped CDP state import/source-browser
survival, and the new screenshot-bound visual-only canvas click.

The final live public-network probe on 2026-10-03 also succeeded through Ash's
actual guarded paths: `web_fetch` retrieved `https://example.com/` with its
sanitized citation; Chromium navigated to the same public site, produced a
bounded PNG screenshot, followed its `Learn more` link to IANA, and navigated
back. A first run intentionally authorized `iana.org` but not its redirect
subdomain and failed closed at the redirect; adding `*.iana.org` allowed the
journey to complete. This is direct evidence that the browser policy remains in
force on a real external navigation rather than only local fixture pages.

Neither `BRAVE_SEARCH_API_KEY` nor `TAVILY_API_KEY` is present on this host,
so this P3F checkpoint does **not** upgrade the P3A search-provider claim to a
live credentialed-service test. Brave/Tavily behavior remains covered by the
validated provider contracts, deterministic transport/normalization tests, and
the current first-party API references recorded in P3A.

Comparator references rechecked on 2026-10-03:
`https://docs.openclaw.ai/tools/browser-control`,
`https://hermes-agent.nousresearch.com/docs/user-guide/features/browser/`,
`https://hermes-agent.nousresearch.com/docs/user-guide/features/computer-use`,
and `https://developers.openai.com/api/docs/guides/tools-computer-use`.

### M4 product decisions

The remaining comparator differences have now been reduced to explicit product
decisions rather than an open-ended feature inventory:

- **Service-verified — optional OpenAI ChatGPT-plan sign-in.** OpenAI now provides an
  official open-source OAuth/PKCE flow that lets eligible users run supported
  Responses API requests using their ChatGPT plan without configuring an API
  key. Ash now implements this as a distinct auth/transport path: profile-aware
  descriptor-anchored private multi-account credentials; stable host identity;
  exact loopback state/nonce/PKCE validation; OIDC signature/issuer/audience/
  nonce checks; issued-client-ID reuse; bounded recovery from first-exchange
  `invalid_grant`; plan-scope enforcement; cross-process serialized rotating
  refresh tokens; revocation-aware logout; live account model discovery;
  explicit status/login/logout/accounts/use/models CLI surfaces; setup wizard
  selection; and public Responses API requests with `store=false`,
  `stream=true`, full history replay, strict terminal handling, canonical
  native function calls, and bounded opaque encrypted reasoning replay. At this
  M4 checkpoint the API-key route remained unchanged; P1C slice 10 later moves
  current first-party GPT-5.6/GPT-6 API-key models onto the same public
  Responses semantics. Deterministic local tests cover the
  auth, replay, setup, routing, recovery, and stream contracts. On 2026-10-01,
  a real interactive OpenAI sign-in completed successfully, live model
  discovery returned the account's selectable catalog, `ash providers test
  openai/gpt-6-astra` verified a real plan-backed Responses completion, and a
  separate two-turn live native-function journey completed through canonical
  assistant/tool replay with provider-reported usage.
- **No separate M4 gap — remote browser control.** Ash already owns a managed
  Playwright browser and explicit loopback CDP attachment with guarded browser
  policy. Cross-machine browser relays/control planes are useful to gateway or
  remote-operations products, but are not a material missing coding-harness
  primitive while ACP/A2A/HTTP/SDK integration remains available for remote
  hosts.
- **No separate M4 gap — richer remote-agent modalities.** Ash already has
  durable local agent DAGs, official ACP client/server interoperability, and
  authenticated A2A delegation/task recovery. Additional presentation or
  deployment modalities become work only when a concrete coding workflow
  requires them.
- **Explicitly rejected for Ash core — gateway/chat-channel/mobile/voice/media
  breadth.** Those are central to general assistant/gateway products such as
  OpenClaw, but do not materially improve Ash's terminal-first coding-harness
  mission enough to justify the product, security, and maintenance surface.

M4 is closed: the ChatGPT-plan path passed the required real interactive OpenAI
sign-in/model-discovery/Responses completion journey, the stronger live
function-call continuation also passed, and the final comparator pass did not
identify another material Ash coding-core gap.

### M5 final Charter audit — closed 2026-10-02

The 2026-10-01 post-closure audit correctly reopened M5 and surfaced several
material production gaps. Those blockers have now been resolved or
scope-qualified with stronger evidence:

- **Production distribution — verified.** GitHub immutable releases are enabled,
  `ash-v0.1.0` is published and reports `isImmutable: true`, and
  `gh release verify` plus `gh release verify-asset` both succeed against the
  published release. The tag resolves exactly to commit
  `01f29c282ed3d34d01433b2a8c79ed778087d0f9`. Release CI completed
  successfully after running the supported-host/conformance matrix, building a
  fresh sdist and wheel, smoke-testing the artifacts, generating checksums and
  provenance, publishing the draft, and verifying immutability. A separate
  post-publication journey downloaded and verified the immutable
  `install-ash.py`, installed `ash-v0.1.0` into an isolated pipx environment
  with the `observability` capability pack, verified `ash 0.1.0`, simulated
  a missing app link, and proved same-ref repair restored the executable while
  preserving the capability pack. After `ash-v0.2.0` shipped, a separate
  isolated published-artifact journey installed `ash-v0.1.0` with the
  `observability` capability pack, created a real schema-v16 session database,
  upgraded that same managed pipx environment to `ash-v0.2.0`, verified the
  capability pack survived and the database migrated to v18 with its original
  message intact, verified the automatic `before-v18-migration` backup remained
  schema v16, restored that backup through `ash storage restore`, rolled the
  managed package back to `ash-v0.1.0`, and proved the old release reopened the
  restored database with the original message and capability pack intact. The
  isolated environment was removed after verification.
- **Production observability gap — addressed locally.** Ash now has an opt-in,
  user-owned OpenTelemetry/OTLP HTTP trace-and-metrics plane with locally owned
  SDK providers, parented turn/model/tool spans, retry/circuit/context/token
  metrics, bounded sampling/export controls, setup/doctor diagnostics, and
  fail-open exporter behavior. The observer boundary is structurally
  content-free: prompts, assistant output, tool arguments/results, paths,
  credential material, and provider error text are stripped before observers
  receive events. A real loopback OTLP collector test verifies trace and metric
  protobuf export and the absence of injected secret content on the wire.
- **Interoperability breadth remains explicitly partial by evidence.** The API-key
  provider row and local-model row remain Partial because live vendor/runtime
  conformance is much narrower than the deterministic protocol coverage,
  especially for LM Studio/vLLM and multi-vendor hosted providers.
- **Several whole-product surfaces remain intentionally scoped relative to
  broader products.** Browser control is loopback/isolated-context rather than
  remote/direct selected-tab or general computer-use breadth; the plugin
  marketplace lacks a first-party hosted/curated public ecosystem; MCP, ACP,
  and A2A intentionally leave unsupported protocol modalities unadvertised.
  These remain documented scope differences rather than hidden production
  deficiencies in Ash's terminal coding-harness mission.
  differences, but the Charter requires explicit evidence that they do not
  create a material whole-product weakness before closure.

Evidence that remains valid from the previous audit:

- **First-run, interrupted, maintenance, and performance journeys:** a bounded
  representative pack passed **42/42** tests covering fresh setup/process
  behavior, a real session journey, turn/crash recovery, maintenance,
  long-session memory behavior, and viewport performance.
- **Advanced journeys:** a separate pack passed **307/307** tests across the
  SDK, HTTP/JSON-RPC, modern MCP, plugin lifecycle, agent-task orchestration,
  and browser command/tool contracts.
- **Hostile/failure/security journeys:** anchored I/O, sandbox/policy,
  environment scrubbing, secret middleware, logging/redaction,
  background-process race defenses, and process-tree cleanup passed
  **345 tests** with **4 environment-dependent skips**.
- **Real provider journey:** optional ChatGPT-plan auth passed a real browser
  OAuth sign-in, live model discovery, `ash providers test
  openai/gpt-6-astra`, and a two-turn native function-call continuation with
  canonical tool-result replay and provider-reported usage.
- **Supported-host CI and packaging:** commit `1304bab` is fully green in
  hosted run `36876005830`, including Linux/macOS,
  Python 3.12/3.13/3.14, quality/packaging, minimum-dependencies, browser,
  Docker/native sandbox, PTY, MCP, and LSP lanes.
- **Comparator sanity check:** current official OpenClaw, Hermes, Claude Code,
  and Codex evidence does not identify another material terminal
  coding-harness-core weakness that should block production readiness. Their
  remaining advantages are primarily ecosystem scale, hosted/desktop/browser
  presentation, gateway/channels/mobile/media breadth, or managed cloud
  execution; Ash's documented scope decisions remain valid.
- **Documentation truthfulness:** the authoritative checklist is the single
  current verdict, while older research/audit files are explicitly labeled as
  dated evidence rather than competing product truth.

**M5 remains closed.** The supported-host CI matrix is green, the production release
path is real and immutable, packaging/install/repair evidence is live rather
than simulated, observability and maintenance gaps are addressed, and the final
comparator pass does not identify a material terminal coding-harness-core
weakness that should block production readiness. Qualified Partial rows remain
truthful evidence boundaries, not open mission blockers.

## 1. Installation And Setup

| Capability | Ash status | Required production behavior |
|---|---|---|
| `ash` console command | Verified locally | Wheel and sdist build; clean-environment console smoke test passes |
| `python -m ash` | Verified locally | Keep as supported fallback |
| Dependency separation | Verified locally | Lean default runtime/provider install, standardized dev group, explicit server/local-embeddings/browser/ACP/A2A capability extras, actionable missing-extra errors, and lockfile/artifact checks |
| First-run wizard | Verified locally | No-key detection, deterministic cancel/back, endpoint retry/save-unverified choices, non-billable model discovery, secret input, atomic related settings, non-TTY guidance, secret-free JSON status, and fresh-process API/local checks |
| API-key providers | Partial | Every built-in cloud route now assembles from a fresh non-interactive process with its provider credential contract (including Google `GEMINI_API_KEY` fallback), while custom endpoints retain fresh-process coverage; deterministic fresh-process CLI loopback E2E proves real streamed completion across the previously covered built-in cloud catalog: Anthropic through the native Messages/SSE protocol with `x-api-key`, protocol-version, and provider-usage assertions, plus the OpenAI-wire routes for OpenAI, Google, OpenRouter, Vercel AI Gateway, DeepSeek, Groq, Mistral, xAI, Together, Fireworks, Cerebras, and NVIDIA with provider-specific bearer credentials, dynamic model-catalog probes where applicable, Together's list-shaped catalog, and Google's client-identification header. Current first-party OpenAI GPT-5.6/GPT-6 API-key models use the public Responses API so native-tool/reasoning semantics match the model contract; older verified OpenAI models retain Chat Completions, unknown IDs fail conservative, and an operator-overridden OpenAI base URL does not inherit first-party capabilities. Hugging Face Inference Providers is additionally wired as a first-class gateway with `HF_TOKEN`, official `/v1/models` discovery, model/provider routing aliases, and conservative capability-floor parsing across its live upstream providers; Vercel AI Gateway is wired as a first-class `AI_GATEWAY_API_KEY` route using its official OpenAI-compatible `https://ai-gateway.vercel.sh/v1` endpoint and `/v1/models` catalog, giving Ash another high-leverage gateway to hundreds of models without widening the transport surface. Both still need real service conformance before joining the live-verified subset. A bounded real OpenRouter service run additionally proved live catalog discovery, a no-tools completion with provider-reported usage, and a coding journey that edited and externally tested a project using an ephemeral credential that was not persisted by Ash; interactive generic onboarding consumes the same readiness-owned catalog shape used at runtime; custom OpenAI-compatible routes fail closed unless exact per-model metadata is explicitly declared; OpenRouter, Hugging Face, Vercel AI Gateway, Mistral, xAI, Together, Fireworks, and Cerebras start conservatively and recover only capabilities proven by bounded provider-owned metadata (including multi-source xAI metadata that fails closed on direct or follow-up alias disagreement about canonical model identity, and selected-model Fireworks management metadata); runtime provider/model switches own retired-provider closure through loop shutdown, surface cleanup failures, and preserve close-once semantics for successful resources across shutdown retries; real vendor cross-version/service interoperability remains broader than the exercised OpenRouter service plus deterministic protocol coverage |
| OpenAI ChatGPT-plan auth | Verified live | Optional first-party `openai/*` auth mode uses OpenAI's open-source Sign in with ChatGPT flow with exact loopback state/nonce/PKCE and ID-token validation, private profile-scoped multi-account registration storage, stable host identity, rotating refresh serialization, revocation-aware logout, live model discovery, user-owned setup/CLI controls, project-config exclusion, and a dedicated stateless Responses adapter enforcing `store=false`, `stream=true`, full canonical history/tool replay, bounded encrypted reasoning replay, and success only on `response.completed`; deterministic auth/provider/runtime regressions pass. The original 2026-10-01 account journey verified sign-in, catalog discovery, plan-backed completion, native function call, canonical tool-result continuation, and provider-reported usage. A second bounded live journey on 2026-10-03, after the P1 stream/cancellation refactors, reconfirmed a refreshable plan registration, the current account model catalog, `ash providers test openai/gpt-6-astra`, and an isolated native `write_file` continuation with provider-authoritative usage. |
| Provider route verification | Verified locally | `ash providers test` separates catalog/model discovery from a bounded no-tools model completion, requires a safe terminal response before declaring the route ready, redacts completion failures, and closes the probe provider; `ash doctor --connect` remains a non-billable catalog/model check |
| Local models | Partial | Ollama URL validation, discovery, health detail, safe bounded pulls, and dynamic tool/context probing are wired; LM Studio and vLLM no longer inherit OpenAI capabilities from wire compatibility, LM Studio consumes its native per-model tool/vision/reasoning/loaded-context metadata, and vLLM preserves served context while generic `supported_parameters=tools` does not enable native auto-tool calling without explicit server capability evidence. Deterministic fresh-process E2E now proves an actual workspace-writing coding turn for every supported local route: Ollama and LM Studio negotiate native tools, while vLLM deliberately uses Ash's text/XML fallback when the server does not prove auto-tool support; all three perform a real `write_file`, replay the tool result, and finish the turn without bearer auth. `/capabilities --refresh` re-probes dynamic manifests, provider streams are explicitly closed on success/retry/cancellation, and runtime lifecycle remains owned by `ollama`, `lms`/llmster, or `vllm serve`. Real cross-version runtime-binary conformance remains unclaimed because those binaries were not installed on the P1 closure host. |
| Custom endpoints | Verified locally | Per-provider credentials are stored in mode-0600 env storage, not TOML |
| Config precedence | Verified locally | CLI > process env > trusted hierarchical project TOML > user TOML > user dotenv > defaults, with exact masked provenance and project security restrictions |
| Config migration | Verified locally | Complete legacy mapping, conflict preservation, strict destination parsing, verified private source/destination backups, exact-content migration records, and future-version refusal |
| `ash doctor` | Verified locally | Human/JSON diagnostics, extension config validation, optional endpoint connectivity probe |
| Update/version check | Verified locally | Explicit GitHub release check with no background telemetry or self-modification |
| Uninstall/reset | Verified locally | Confirmed selective reset for config, sessions, cache, or all local state |

## 2. Core Agent Runtime

| Capability | Ash status | Required production behavior |
|---|---|---|
| Streaming model loop | Verified locally | Cancellation-safe typed events, provider-neutral completion outcomes, mandatory terminal chunks, post-terminal output rejection, fail-closed EOF/truncation/filter handling, and no-replay retry/failover after output |
| Native tool calling | Verified locally | Capability-selected native schemas/calls are isolated from text parsing, malformed/truncated/cross-protocol calls are refused, and native Anthropic reasoning/redacted/web-search citation blocks are captured in provider-neutral outcomes |
| XML fallback tool protocol | Verified locally | Enabled only for explicitly non-native providers, with incremental text/reasoning, literal-markup finalization, incomplete-control rejection, and no native-call crossover |
| Tool execution boundary | Verified locally | Approved intents persist before dispatch; pre-hooks and middleware can stop an unstarted call; every dispatched local, plugin, and MCP tool call runs exactly once by default. Returned failures are terminal, and exceptions or lost results after dispatch are durably marked ambiguous rather than replayed. |
| Parallel tool calls | Verified locally | Independent read-only calls run concurrently with deterministic result order; cancellation preserves already persisted dispatch intent |
| Turn steering | Verified locally | Bounded durable guidance queue applies at safe iteration boundaries through interactive CLI, SDK, and HTTP |
| Interrupt/cancel | Verified locally | `/cancel` preempts live interactive turns, propagates cancellation, clears pending steering, and finalizes the turn journal |
| Retry policy | Verified locally | One harness-owned policy retries only classified pre-output transient failures, honors bounded Retry-After, adds jittered exponential backoff, preserves cancellation, emits redacted events, and disables nested SDK retries |
| Circuit breaker | Verified locally | Exhausted transient requests open provider-keyed state, fail fast during cooldown, expose `/status` and events, allow a half-open probe, and reset on success |
| Long-running process control | Verified locally | Managed start/list/poll/stdin/stop with process-tree cleanup |
| Structured output mode | Verified locally | One-shot JSON Schema injection with strict JSON parsing/validation; JSON and stream-JSON terminal output is released only after validation, successful completions include parsed `structured_output`, and invalid model output is a stable `output` error rather than an internal failure |
| Model capability negotiation | Verified locally | Tools, vision, reasoning, local status, and known context/output limits use provider/model evidence rather than wire-protocol identity; Ollama, OpenRouter, Hugging Face, Mistral, xAI, Together, Fireworks, Cerebras, LM Studio, vLLM, and generic OpenAI-compatible routes negotiate bounded provider-owned metadata before use where available; exact IDs and unique provider aliases resolve consistently, conflicting/missing/malformed/ambiguous/different-model evidence stays conservative, and `/capabilities` distinguishes dynamic evidence even inside failover chains |
| Provider failover | Partial | Ordered fallback only before first emitted chunk; static/dynamic chains enforce tool-protocol parity, expose a conservative whole-chain capability envelope, use the maximum child token estimate, forward per-turn output ceilings to every child, and keep configured models/failures visible. New opaque replay state records the producing model; continuation selects exactly that owner after a successful backup and a fresh-runtime database reload. Direct unowned replay, legacy unknown origins, conflicting sources, and unavailable or ambiguous owners fail closed. Credential/account affinity, true separate-process continuation and expanded provider combinations require further verification |

## 3. Context And Memory

| Capability | Ash status | Required production behavior |
|---|---|---|
| Token accounting | Verified locally | Provider usage and cache tokens are normalized; missing usage is estimated from the compacted prompt and streamed/native response, marked provider/estimated/mixed across TUI and structured surfaces, and estimated token/cost portions are persisted separately |
| Context budget allocation | Verified locally | Configurable system/tool/history/repo-map/memory budgets are enforced before compaction and shown by `/context`; text, directory, and image attachments have a model-counted combined cap that defaults to 25% of usable input context and refuses overflow without silent clipping |
| Automatic compaction | Partial | Extractive summaries operate for histories without opaque provider replay state. With retained reasoning, Ash preserves the exact prefix or fails closed; a provider-compatible reasoning checkpoint is still needed |
| Manual `/compact` | Partial | Forces compaction for compatible histories while preserving the durable transcript; opaque replay state cannot be locally rewritten |
| Tool-output pruning | Partial | Stale large results may be pruned when no opaque reasoning replay state is retained; history containing it is preserved unchanged |
| Prompt caching | Verified locally | First-party Anthropic/OpenAI automatic controls and retention mapping; normalized reads/writes/hit rate persist and surface through CLI, SDK, HTTP, and JSON-RPC; custom/local endpoints remain untouched ([OpenAI](https://platform.openai.com/docs/guides/prompt-caching), [Anthropic](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)) |
| Repository map | Verified locally | Incremental Tree-sitter symbols/imports for Python, JS/JSX, TS/TSX, Go, Rust, Java, C/C++, and C#; configured/Git ignores, active-file ranking, and CLI/SDK injection |
| Project instructions | Verified locally | Trusted hierarchical project discovery with ordered `ASH.md` → `AGENTS.md` → `CLAUDE.md` compatibility fallbacks per scope; instructions refresh between model iterations while preserving session prompt layers; successful file reads activate the applicable nested rule chains for the next model iteration, including deterministic union for parallel reads without unrelated sibling scopes; bounded `@import` expansion, diagnostics, and conservative conflict lint across user/project/imported instructions |
| User instructions | Verified locally | Global `~/.ash/ASH.md` is loaded with a bounded size |
| Session memory | Verified locally | Redacted summaries are searchable across title, ID, and persisted summary metadata without raw transcript concatenation |
| Project memory | Verified locally | Explicit project-scoped index/search/export/clear controls plus opt-in trusted-workspace auto-indexing bounded by file count, file size, and configured exclusions; relative persistence is anchored to the selected workspace and workspace re-indexing prunes missing/unsafe indexed files |
| Project-memory retrieval | Verified locally | One private per-workspace SQLite index owns canonical chunks, FTS5 lexical rows, and optional embedding vectors. Lexical retrieval is always available when project memory is enabled; OpenAI or local ONNX embeddings are explicit opt-ins, query-time embedding failure falls back to lexical search, incompatible embedding identities discard only stale vectors, and hybrid retrieval fuses lexical/vector ranks without mixing raw score scales |
| Memory privacy | Verified locally | Recalled project memory is explicitly framed to the model as untrusted data rather than instructions/authorization; memory database and parent identity checks reject redirection/substitution, POSIX database sidecars are private, terminal search output is control-safe, and bounded redacted project-memory export remains available |

## 4. Sessions And Recovery

| Capability | Ash status | Required production behavior |
|---|---|---|
| Durable sessions | Verified locally | SQLite schema migrations, lifecycle, integrity checks, backup, and restore |
| Resume and continue | Verified locally | `-c` resumes the latest project session; `-r` and `/resume` accept exact IDs or case-insensitive names with ambiguity and wrong-project refusal |
| Session picker/list/search | Verified locally | Bare `-r` and `/resume` open a searchable, keyboard-navigable, project-scoped picker with metadata-only filtering and on-demand bounded transcript preview; top-level list/search also supports JSON output ([Claude Code session behavior](https://code.claude.com/docs/en/sessions)) |
| Session naming | Verified locally | Rename and stable persisted display names |
| Fork session | Verified locally | New durable session from a selected message boundary |
| Rewind conversation | Verified locally | Complete-turn transcript rewind plus optional conflict-preflighted multi-turn file restoration; usage totals are adjusted and filesystem changes roll forward if the database phase fails |
| File checkpoints/undo | Verified locally | Direct edit tools persist each call's pre-edit bytes and mode atomically, then finalize content hashes and modes under the durable provider tool-call ID; provider call identity is available before checkpoint middleware runs; participating Ash workspace mutations are serialized across processes for the checkpoint/edit/finalization lifecycle; undo/rewind preflight complete hash-and-mode chains, resume a hash-proven partial restore after a hard stop, and refuse changed files before mutation; checkpoint diffs include recorded mode changes. Checkpoints created before schema v21 have no saved after-mode, so their permission-only changes remain hash-only |
| Session export/import | Verified locally | Versioned redacted JSONL/Markdown export and validated JSONL import |
| Crash recovery | Verified locally | The turn journal only permits started -> completed or started -> interrupted; repeated completion is an idempotent no-op; recovery receipt finalization is exactly once and checkpoint restoration is scoped to the same session and turn; an interrupted turn cannot be relabeled completed to bypass the durable recovery receipt required for explicit context restart. Approved tool intent is persisted before dispatch. Real Linux SIGKILL/restart probes prove pre-dispatch calls remain not-run, dispatched non-file side effects are marked ambiguous without replay, hash-proven in-flight edits are compensated, pre-finalization or independently changed files are preserved for inspection, active sessions are protected by a cross-process runtime lease so a second process cannot misclassify a live turn as crashed, and a later resume remains idempotent after the active owner exits; `/recovery` names restored workspace files and directs ambiguous `run_command` outcomes to inspect the workspace and affected external systems |
| Session retention | Verified locally | Configurable automatic cleanup plus explicit project prune and vacuum |
| Cost/token history | Verified locally | Built-in pricing defaults for current major Anthropic, OpenAI, DeepSeek, and Groq models; explicit user pricing overrides remain authoritative |
| Persistent long-horizon Goals | Verified locally | One durable foreground Goal per session persists objective, bounded redacted evidence, lifecycle, and continuation usage in SQLite; model-visible Goal context survives ordinary turn boundaries; automatic continuation requires a real non-Goal tool action and is bounded by a configurable 1–100-turn window; completion requires explicit evidence; cancellation/runtime failure pauses conservatively; pause/resume/clear are host-owned controls; SDK and interactive `/goal` surfaces share the same state |

## 5. CLI And TUI Experience

| Capability | Ash status | Required production behavior |
|---|---|---|
| Multiline editor | Verified locally | Prompt-toolkit editor with persistent history and multiline bindings |
| Responsive hybrid terminal UI | Verified hosted | One non-full-screen prompt-toolkit surface owns the active turn, composer, cached header/footer, completion menu, and approval selector; committed turns are emitted once to native terminal scrollback, mouse reporting stays disabled, live Markdown/output is bounded and cached, and raw PTY regressions pass on Linux and macOS in hosted CI |
| Streaming transcript | Verified locally | Immutable semantic user/assistant/reasoning/tool/approval/status/error entries remain durable; only bounded current-turn state is redrawn, response tokens accumulate in chunks, finalized output is committed once to native scrollback, and durable-session hydration renders a bounded semantic recap |
| Markdown/code rendering | Verified locally | Streamed Rich Markdown with fenced-code highlighting and bounded repaint frequency |
| Diff preview | Verified locally | Bounded unified and selectable persisted side-by-side previews for writes/replacements/patches are wired into the interactive approval flow; `/diff --turn` also shows checkpointed file-mode changes |
| Approval dialog | Verified locally | Allow once, exact/broad session, exact/edited project scopes, persisted exact deny, verified command-prefix project scopes, bounded deny-with-feedback, and compact retained common/advanced selectors are wired |
| Status line | Verified locally | The persistent row keeps cached model, reasoning availability, cwd, and a right-aligned context-usage bar; non-default permission or degraded-isolation state is surfaced only when operationally important, while detailed cost/cache/session diagnostics remain available through explicit commands |
| Themes | Verified locally | Validated dark/light palettes are wired through config precedence, streamed Rich panels, approvals/status output, and the retained prompt surface; screen-reader/no-color fallback remains ANSI-safe |
| Configurable keybindings | Verified locally | Cross-platform newline/editor actions with collision validation |
| Vim input mode | Verified locally | Optional Emacs or Vim prompt-toolkit editing mode |
| External editor | Verified locally | Prompt-toolkit external-editor integration |
| Image/file attachments | Verified locally | Scoped text/directory and bounded PNG/JPEG/GIF/WebP `@path` inputs, vision capability refusal, model-relative attachment token budgets, native Anthropic/OpenAI blocks, fixed image token estimates, and metadata-only persistence |
| Prompt history search | Verified locally | Persistent prompt-toolkit file history and reverse search |
| Desktop notifications | Verified locally | Opt-in completion/approval events, conservative OSC 9/BEL auto detection, tmux passthrough, TTY gating, control-character stripping, bounded optional previews, and failure isolation ([Claude Code behavior](https://code.claude.com/docs/en/terminal-config), [Codex backend](https://github.com/openai/codex/tree/main/codex-rs/tui/src/notifications)) |
| Accessibility | Verified hosted | Dedicated screen-reader mode forces linear non-rewriting output, inline rendering, no color/token bar, reduced motion, and a reduced-dynamic prompt; real tmux PTY E2E covers that Ash-owned terminal contract on Linux in hosted CI. Native Windows still requires its own runtime and accessibility evidence. Ash does not claim certification of the external terminal emulator or VoiceOver/Orca stack, which is outside the harness process boundary |

## 6. Commands And Modes

| Capability | Ash status | Required production behavior |
|---|---|---|
| Central slash-command registry | Verified locally | Metadata, aliases, parsing, completion, and stable help |
| `/help` | Verified locally | Filterable text fallback plus full-screen searchable overlay with navigation, details, aliases, and screen-reader/non-TTY fallback |
| `/status` | Verified locally | Runtime model/mode/workspace/session plus persisted token, cache, and cost diagnostics |
| `/model` and `/models` | Verified locally | Configured custom/local/built-in catalogs, capability labels, context/output budgets, and opt-in live endpoint discovery through `/models --refresh` are wired |
| Runtime `/capabilities` | Verified locally | Active-loop manifest reports negotiated tools/vision/reasoning/local status, context/output budgets, and whether evidence is dynamic or from the default registry |
| `/new`, `/resume`, `/sessions` | Verified locally | Durable session lifecycle and missing-ID errors |
| `/rename`, `/fork`, `/tree` | Verified locally | Atomic complete-turn transcript forks, durable parent/root lineage, redacted branch metadata, stable parent-first navigation, and tree-aware retention across CLI/SDK/HTTP/JSON-RPC |
| `/compact`, `/context` | Verified locally | Context compaction, budget inspection, and last-turn cache hit metrics; explicit bounded workspace memory indexing is available from the REPL |
| `/cancel` | Verified locally | Cancel the active provider/tool turn while retaining already completed work |
| `/goal` | Verified locally | Create/status/pause/resume/clear one durable foreground Goal; resume grants a fresh bounded continuation window and immediately returns to normal permissioned turn execution |
| `/clear`, `/rewind`, `/undo` | Verified locally | New-session clear, complete-turn transcript rewind with optional `--files`, and conflict-aware latest file undo; file restoration can be retried after a hard stop when every current file matches a durable checkpoint boundary |
| `/diff` | Verified locally | Current, staged, path-scoped Git diff plus latest per-turn checkpoint content and mode diff with conflict refusal |
| `/recovery` | Verified locally | Persisted interrupted-turn report names compensated files and gives workspace-aware inspection guidance for ambiguous shell command outcomes; Ash never silently replays them |
| `/review` | Verified locally | Bounded reviews for worktree/untracked, staged, commit, or current branch versus base |
| `/plan` mode | Verified locally | Explicit toggle, editable sprint contract, approval gate, and execution transition |
| `/permissions` | Verified locally | Inspect/change mode plus versioned project allow/ask/deny rules with stable IDs, exact/string-prefix/argv-prefix matchers, JSON output, precise removal, and legacy migration ([Claude Code rule model](https://code.claude.com/docs/en/permissions)) |
| `/sandbox` | Verified locally | Active backend, tier, capabilities, network policy, and effective Docker resource-limit diagnostics |
| `/mcp` | Partial | Top-level add/remove/list/status config supports JSON and env/header metadata plus safe OAuth credential health (`missing`, `usable`, `expired`, `invalid`, or `unavailable`) without exposing secrets; `ash mcp probe SERVER` performs an explicit bounded live connection, reports negotiated protocol/server capability/tool-count metadata in text or JSON, and redacts failure diagnostics; POSIX OAuth persistence is descriptor-anchored with no pathname fallback, while unsupported platforms fail closed before credential access; local stdio configs snapshot an existing cwd identity when trusted and both client/server launchers require that same directory identity at spawn while retaining descriptor-scoped post-open cwd protection; REPL status reports live transport/auth/tool/error summaries in text and structured JSON, tools/resources/prompts use live clients, explicit login/logout atomically reloads affected tooling, targeted `/mcp refresh SERVER` reconnects one server while preserving others, replacement-server list-change notifications are accepted only when the replacement declared `listChanged`, valid notifications clear prior protocol-status errors, and explicit `watch`/`unwatch`/`watches` commands manage bounded session-scoped resource subscriptions with watch mutations serialized against targeted reconnect so concurrent changes are not lost or resurrected; MCP 2026-07-28 stateless discovery/MRTR support now negotiates the official `io.modelcontextprotocol/tasks` extension, transparently drives server-directed tool tasks through bounded `tasks/get` polling, deduplicated `tasks/update` input responses, JSON-RPC failure propagation, cooperative `tasks/cancel`, and task-ID HTTP routing while retaining the 2025-11-25 legacy task wire separately; active modern tasks open best-effort task-ID `subscriptions/listen` streams so valid `notifications/tasks` updates can wake long polls immediately, with declined/lost streams falling back to the same bounded polling path; modern task IDs plus latest task state, answered-input fingerprints, original Ash call/turn/session identity, verified MCP tool contract metadata, and a v13 non-secret fingerprint of the originating resolved server configuration plus negotiated `serverInfo` are persisted durably in the session database; persistence failure requests task cancellation rather than continuing unrecoverably, restart resumes the same task ID through `tasks/get` without replaying `tools/call`, preserves already-answered input-request fingerprints, validates the recovered result against the same tool contract and server identity, atomically reconstructs at most one model-visible tool result, cleans stale durable rows after normal/local completion, refuses to send old task IDs to a repointed server alias, and fails closed while the original server or exact tool contract is temporarily unavailable; fingerprintless v12 task rows fall back to Ash's non-replay ambiguous-outcome recovery rather than being sent to an unverified server; 2026 tool output schemas and `structuredContent` accept arbitrary JSON roots while legacy protocol revisions retain their object-root requirement |
| `/skills`, `/plugins`, `/hooks` | Verified locally | Namespaced components and executable tool protocols are inspectable; local install/enable/disable/confirmed-uninstall and live reload close and replace plugin hosts |
| `/agents` | Verified locally | Slash status/stop/resume, persisted status/report/message inspection, live steering/stop acknowledgement, isolated branch lifecycle, durable task filtering, and cursor-based replay of redacted v1 task events |
| `/doctor` | Verified locally | Runs the local health report in-session |
| Shell escape (`!`) | Verified locally | Commands use the normal policy, sandbox, persistence, and audit path |
| File mention/completion (`@`) | Verified locally | Workspace file/directory/text/vision expansion plus fuzzy symbol and live MCP-resource mention expansion are wired through bounded, provenance-marked attachments with fail-closed lookup and budget enforcement |
| Custom commands | Verified locally | User/trusted-project Markdown commands, arguments, namespacing, listing, completion |

## 7. Built-In Coding Tools

| Capability | Ash status | Required production behavior |
|---|---|---|
| Read file/ranges | Verified locally | Ranged reads support UTF-8 plus BOM-tagged UTF-8/16/32, report raw-byte SHA-256 and encoding, block binary content, and expose stable truncation metadata |
| Write/create file | Verified locally | New files use UTF-8; atomic overwrites and exact edits preserve BOM-tagged UTF-8/16/32 encodings, supplied newlines, modes, path scope, and stale-read race checks |
| Exact replace/edit | Verified locally | Bounded exact replacement has diff diagnostics, optional stale-read SHA-256 protection, and atomic multi-edit support |
| Patch application | Verified locally | Validated multi-file Git patch with dry-run and atomic check/apply |
| List/glob files | Verified locally | Bounded production tools with workspace scoping |
| Text/regex search | Verified locally | Descriptor-scoped bounded Python text/regex search with file-size, scan-entry, capture-size, result-count, regex, and glob controls |
| Symbol/code search | Verified locally | Read-only `find_symbol` and `find_references` tools use the incremental Tree-sitter index, exact locations, case controls, globs, and bounded results |
| Deferred tool search | Verified locally | Large built-in/plugin/MCP catalogs expose an essential set plus `search_tools`; ranked matches fitting the activation/context budget activate exact schemas on the next iteration, omit duplicate schema metadata for native providers, report omitted matches, and reset per session; only visible schemas consume provider schema budget |
| Shell execution | Verified locally | Foreground and managed background commands share fail-closed sandbox injection, process-tree termination, and child env scrubbing; foreground stdout/stderr stream as call-correlated, incrementally redacted, bounded events through inline TUI, viewport, SDK, and stream-JSON surfaces |
| Git status/diff/log | Verified locally | Read-only bounded Git inspection tools |
| Git commit | Verified locally | Explicit commits require a path scope and refuse any pre-existing staged index state before staging; staged additions are secret-scanned and Git hook/stdout/stderr failures are surfaced. Automatic per-turn commits are stricter: candidates come only from successful Ash file mutations, `auto_commit_paths` acts only as an allowlist, paths dirty at turn start are skipped, post-edit SHA-256 ownership is rechecked before and after staging, and real dirty-repo journeys preserve same-file user edits instead of absorbing them. Explicit approved commits remain full-path scoped rather than hunk-owned. |
| Tests/build/lint diagnostics | Verified locally | `run_command` parses bounded compiler/lint/pytest diagnostics into model-visible path, line, symbol, code, and message fields and aggregates pytest/MyPy/Ruff summary counts |
| Web fetch/search | Verified locally | Guarded HTTP(S) fetch plus Brave/Tavily live search with credential auto-detection, auto fallback, fixed endpoints, freshness, bounded normalized sources, provider provenance, shared domain filtering, and durable citation objects are wired |
| Browser automation | Verified locally + live public probe | Optional Playwright pack owns an isolated Chromium context with public-host/domain routing for requests and WebSockets plus user-owned exact loopback origins for local development apps, blocked service workers/password fills, bounded ARIA snapshots and visible-frame refs, structured modern interactions, explicit dialog state, bounded screenshots, screenshot-hash-bound coordinate fallback for visual-only controls, safe workspace uploads and atomic bounded workspace downloads, setup/doctor support, deterministic cleanup, opt-in private Ash-owned persistent profiles, and loopback-only CDP attachment through a separate Ash-owned policy context. `browser_allowed_local_origins` accepts only exact HTTP(S) localhost/loopback origins and does not authorize LAN/private-network targets. Existing-browser auth reuse is explicit and requires user-owned `allowed_web_domains`; only matching cookies/localStorage are copied, unrelated/future credential categories are dropped, and the source browser remains untouched. `/browser inspect` reads only bounded/redacted tab inventory; `/browser status`, `/browser connect`, `/browser disconnect`, and `/browser reset-profile` provide inspectable attach, detach, scope, and revocation controls. Complete real Chromium E2E covers interaction/state/security breadth, and a live public-network navigate/screenshot/click/back journey verifies the guarded external path. Browser-specific remote relays/remote CDP are intentionally out of core: remote deployments run Ash beside the browser and use ACP/SDK/HTTP/A2A according to their approval and trust model |
| General desktop computer use | Scope-closed | Not a core Ash capability at this phase. Coding workflows use files/shell/Git/LSP/browser first; command subprocesses do not inherit desktop-session authority by default, and only explicit user-owned environment forwarding can expose it. A future native-GUI provider/plugin requires a concrete engineering workflow plus its own screen/accessibility/input/permission contract rather than piggybacking on shell or browser authority |
| Ask-user tool | Verified locally | Typed blocking question with bounded options and explicit empty-answer failure |
| Todo/plan tracking | Verified locally | Persisted sprint checklists are inspectable and updatable from the top-level CLI; active plan state is injected into every runtime model request with bounded context accounting |

## 8. Safety, Trust, And Permissions

| Capability | Ash status | Required production behavior |
|---|---|---|
| Workspace path boundary | Verified locally | Canonical scope checks plus symlink/junction rejection; the selected workspace-root directory identity is pinned for the runtime lifetime and descriptor-scoped operations verify the root they actually opened, so whole-root replacement requires restart; POSIX reads, directory listings, creates, no-clobber writes, edits, and patches use descriptor-anchored no-follow operations, with identity/content revalidation fallback on Windows |
| Trusted-folder prompt | Verified locally | Project instructions, skills, hooks, plugins, and MCP are trust-gated |
| Fine-grained policy engine | Verified locally | Deny-first then ask/allow precedence, mode circuit breakers, stable scoped rules, conservative tokenized command-prefix parsing, managed policy layers, AND-composable same-argument constraints, traversal-safe path prefixes and whole-path `*`/`?` globs, exact-vs-wildcard domain scoping, safe case-insensitive filename extensions, bounded text containment, strict positive-integer maxima, and bounded string-set membership are enforced |
| Approval persistence | Verified locally | Atomic mode-0600 versioned rules, version-1 migration, stable IDs, exact session/project scopes, command-prefix project scopes, scoped denial, slash/top-level inspection, removal, and clear |
| Read-only plan mode | Verified locally | Non-read tools are denied by the central policy |
| Auto-edit mode | Verified locally | Reads/edits allowed while commands and external tools remain gated |
| Full auto mode | Verified locally | CLI startup, runtime mode switching, SDK, sandbox diagnostics, and subagent workers require both full OS isolation and aggregate CPU/memory containment for safe auto-approve; `auto` selects Docker with non-zero limits, native-only/unbounded configurations fail closed, and the explicit unsafe override remains an operator-owned escape hatch |
| Dry-run mode | Verified after fix | No side effects, including hooks and subagents |
| OS sandbox | Partial | Fail-closed workspace-write Bubblewrap **0.12.0+** on Linux (older or unparseable versions are rejected because CVE-2026-87766 affects `<0.12.0`), scoped `sandbox-exec` profile on macOS, verified Docker image fallback on supported native hosts, and clearly labeled approval-controlled direct mode. Bubblewrap requires a private user namespace, disables nested user namespaces, and exposes a compatibility allowlist under `/etc` rather than the whole host directory. Docker execution defaults to cgroup-backed **4096 MiB RAM**, **2 CPU**, and **256 PID** limits; RAM/CPU are user-owned validated controls (`0` disables the corresponding limit), flow through ordinary commands, subagents, and executable-plugin runtime/staging, and project config cannot weaken them. Safe `auto_approve` treats resource containment as a capability boundary: `auto` skips native backends and selects Docker only when both CPU and memory limits are non-zero, otherwise startup/worker execution fails closed unless the operator explicitly enables the unsafe override. Bubblewrap and macOS remain approval-gated native isolation and do not claim aggregate CPU/memory containment. The hosted Linux Docker E2E now passes against the real container cgroup files, verifying the configured memory, CPU, and PID ceilings. Docker's full-isolation claim remains scoped to code running inside the container under Ash's documented trusted-host/OS-account boundary; its ordinary workspace bind is a daemon-resolved host pathname and is not claimed to resist concurrent replacement by an independently hostile same-account host process. WSL2 may reuse the Linux sandbox path experimentally, but no real WSL2 security/workflow gate has been verified; native Windows sandboxing is unsupported |
| Network isolation | Verified locally | Bubblewrap network namespace, macOS profile rules, and Docker `none` networking default to blocked; `web_fetch` separately enforces public-host validation and optional domains |
| Environment scrubbing | Verified locally | Foreground/background commands and Git hooks receive only a scrubbed operational env plus an explicit user-owned variable-name allowlist; MCP stdio servers receive only explicit server env; project config cannot grant command variables, isolated backends preserve the policy, and Docker arguments never contain values |
| Prompt-injection isolation | Verified locally | Every provider request declares an explicit untrusted-content boundary, tool responses carry provenance/policy guidance, and structured per-fragment provenance is inspectable through `/context --provenance`; permissions, sandboxing, redaction, and audit enforcement remain independent |
| Secret scanning/redaction | Verified locally | Runtime logs, persisted messages/tool calls, tool output, and exports are redacted; auto-commit blocks high-confidence secrets in staged additions without echoing values |
| Audit log | Verified locally | Tool approvals, blocks, outcomes, and interactive permission-mode decisions are persisted with a tamper-evident hash chain plus CLI list/verify/export |
| Enterprise policy layers | Verified locally | Platform-managed deny/ask files load before user rules, survive mode changes, appear in status, and invalid/unreadable policy fails startup closed |

## 9. Extensibility

| Capability | Ash status | Required production behavior |
|---|---|---|
| MCP stdio client | Verified hosted | Current negotiation, bounded 8 MiB framing with immediate pending-request failure, tools, resources/templates, prompts, pagination, progress, bidirectional cancellation, logging, roots, and coalesced atomic list-change refresh with under-write-lock contract proof are wired. A pinned official MCP Python SDK **2.2.0** server passes real stdio `server/discover` negotiation for **2026-07-28**, `tools/list`, and `tools/call` through Ash both locally and in hosted CI; that conformance probe also exposed and fixed explicit virtualenv-launcher canonicalization that previously stripped the configured venv path. Client sampling and form elicitation are user-owned opt-ins with associated-request enforcement, bounded payloads, explicit review/decline, no hidden tool/context/task use, sensitive-form rejection, and headless callback requirements. URL elicitation and sampling tools/context/task augmentation remain unadvertised. Experimental required-tool task execution with optional task status notifications plus polling fallback and validated tasks/list observability is also wired |
| MCP HTTP transport | Verified hosted | Strict JSON-RPC JSON/buffered-SSE POST responses, case-safe headers, initialization-only validated session IDs, generation-locked 404 reinitialization, cross-session pagination restart, catalog reconciliation, no replay of rejected tool calls, cleanup, OAuth 2.1 protected-resource plus ordered OAuth/OIDC discovery, S256 PKCE, resource indicators, configured Client ID Metadata Documents/preregistered clients or DCR fallback, descriptor-anchored private resource-bound token storage on supported POSIX systems with fail-closed unavailable diagnostics elsewhere, cross-process serialized credential mutation, refresh de-duplication, explicit login/logout, insufficient-scope step-up guidance, and CLI project-config persistence that requires environment indirection for credential-bearing env/header/command-option values instead of writing literal secrets into `.mcp.json`; a pinned official MCP Python SDK **2.2.0** Streamable HTTP server passes real **2026-07-28** `server/discover`, `tools/list`, and `tools/call` conformance through Ash both locally and in hosted CI; experimental required-tool task execution, version-aware pre-2026 GET/SSE with Last-Event-ID plus retry handling, and legacy HTTP+SSE endpoint discovery on one persistent stream are wired; live multi-vendor OAuth conformance remains |
| MCP `2026-07-28` request headers | Verified locally | Static `x-mcp-header` validation, duplicate/limit/name/location rejection, method and identity mirroring, nested primitive parameter extraction, safe/Base64 header encoding, HTTP-only enforcement, and tool-call wiring are covered by focused tests; modern stateless requests also send required protocol/method/name routing metadata, consume mandatory `resultType`, and preserve opaque MRTR `requestState` across bounded retries |
| MCP `2026-07-28` stdio detection | Verified locally | `server/discover` probing uses modern metadata and validates results; valid 2026 servers activate the stateless per-request core without `initialize`, support bounded MRTR plus correlated `subscriptions/listen` list/resource streams, and use `notifications/cancelled` for stdio subscription teardown; unsupported/newer versions fail deterministically while non-modern probes fall back to the legacy handshake |
| MCP `2026-07-28` HTTP detection | Verified locally | `server/discover` over Streamable HTTP uses modern routing/version metadata, activates stateless requests without protocol sessions, consumes bounded long-lived `subscriptions/listen` SSE streams for list/per-resource updates, and tears HTTP subscriptions down by closing the stream rather than POSTing cancellation; malformed modern results fail closed while non-modern compatibility responses fall back to legacy initialization |
| MCP schemas/results | Verified locally | Exact version-aware input/output schemas, isolated non-coercing validation with no remote fetches, bounded content checks, complete rich result envelopes, output-schema checks, application-error semantics, and exact JSON-RPC error data are preserved without unsafe call replay |
| MCP tool namespacing | Verified locally | Simple identities retain `mcp__server__tool`; non-portable or over-64-character identities receive deterministic provider-portable aliases while the exact remote MCP name remains the wire/recovery identity. Collision checks remain fail-closed across and within servers |
| MCP resources/prompts | Verified locally | Browse in TUI, invoke/read through policy-gated model tools, declared revisioned list changes, explicit live lists, and atomic `/mcp refresh` lifecycle reporting are wired. Resource watching is explicit and session-scoped: modern 2026 servers use bounded per-URI `resourceSubscriptions`, legacy servers use `resources/subscribe`, valid updates emit `mcp.resource.updated`, and active watches are restored across targeted/full reloads and legacy HTTP session recovery without silently auto-subscribing ordinary reads |
| Skills | Verified locally | Bounded standard `SKILL.md` discovery and progressive activation with trust are wired into the runtime. Legacy in-process executable skills remain a library-only unsafe compatibility API rather than a runtime/CLI feature; their standalone boundary is explicit opt-in, cannot fabricate missing tools, and validates secured Python source/declared identity before executing reloads |
| Plugins/extensions | Verified locally | Transactional local lifecycle, dependency and reverse-dependency validation, lifecycle-serialized enable/disable/uninstall topology decisions, and a durable per-root crash journal that rolls back interrupted pre-commit mutations or finalizes committed cleanup before later plugin discovery/use. Journal recovery binds the plugin root, managed activation-state parent, provenance, activation bit, and transaction-owned tree identities; ambiguous replacements fail closed, and staging/backup/quarantine/conflict artifacts are excluded from discovery. Inventory, project trust, namespacing, declarative components, and Plugin API v1 tools use strict bounded JSON-RPC subprocesses with read-only/no-network isolation, ordinary policy/audit/events, no side-effect replay, live replacement, and deterministic cleanup. Safe executable-plugin runtime additionally requires bounded Docker (full read isolation plus aggregate CPU/memory containment); Bubblewrap/native-only execution is available only through the explicit unsafe plugin compatibility override. Runtime-tool reloads are serialized, refuse active-turn/shutdown replacement, retain ownership of rejected hosts whose cleanup fails, retry that cleanup before later publication and during shutdown, and report persisted plugin mutations separately from retryable live-reload failures |
| Plugin marketplace | Partial | Trust-reviewed HTTPS Git source installation uses explicit refs, shallow temporary checkouts, metadata removal, all existing lifecycle/component safety gates, and an isolated non-interactive Git environment that strips unrelated secrets/proxy/Git overrides, disables user/system Git configuration and credential prompts, and uses an Ash-owned empty home/config directory; optional local or HTTPS signed catalogs use pinned Ed25519 keys plus exact revision binding; HTTPS catalogs use bounded no-redirect fetches and a private cache; catalog v1 remains compatible for one-catalog workflows, while signed catalog v2 binds a lowercase publisher namespace, repeatable `--catalog` selection aggregates distinct publishers, bare duplicate plugin names fail as ambiguous, and `@publisher/plugin` selects the exact signed source/ref/digest; duplicate publisher namespaces and mixed v1/v2 multi-catalog selections fail closed; profile-scoped `ash marketplace list/add/remove` persists a user-owned publisher-to-source registry only after signed v2 verification, pins both signing key ID and verified Ed25519 public-key SHA-256 fingerprint, re-verifies both on every search/install/update, rejects publisher/signer drift (including key-material replacement under a reused key ID), requires legacy registrations without a fingerprint to be explicitly re-registered, preserves explicit `--catalog` precedence and the legacy single-catalog environment fallback, and cannot be injected by project config; managed installs persist Ash-owned source/ref/resolved-commit/version/publisher plus explicit `git` versus `catalog` origin under the descriptor-anchored lifecycle lock and durable crash journal, keep the previous tree recoverable until the committed tree/provenance/activation checkpoint, roll back interrupted pre-commit replacement, finalize post-commit cleanup after restart, reject replacements/updates that would newly violate installed reverse-dependency constraints, conservatively treat publisher-less v1 provenance as update-ineligible rather than guessing its trust source, and clear stale remote provenance on local replacements; `ash extensions update NAME` plus `/plugins update NAME` provide first-class single-plugin updates with direct-Git commit no-op detection, signed-catalog re-resolution, candidate identity/dependency/component validation, provenance-anchored recovery of damaged/missing local payloads when upstream changed, exact-tree rejection of tampered no-op updates, atomic replacement, disabled-state preservation, provenance-only update reporting, and unchanged outcomes without reload; `ash extensions update --all` plus `/plugins update --all` select tracked installs deterministically, keep unrelated plugins on independent atomic update boundaries, continue after ordinary per-plugin failures, retry dependency-ordering failures after the first pass, and coordinate genuine dependency-version deadlocks by atomically persisting a bounded quiesce intent for the connected component, temporarily disabling that component, applying each verified candidate through the existing per-plugin crash-safe lifecycle, validating the final enabled graph, and restoring the previous activation set only after it is valid. Crashes or invalid candidates leave the cohort disabled with durable resume intent; rerunning update-all resumes the same targets without exposing an enabled broken graph. This is deliberately not claimed as a simultaneous cross-tree atomic swap; Ash still lacks a first-party hosted/curated public marketplace ecosystem comparable to ClawHub |
| Hooks | Verified locally | Versioned session/turn/model/tool/error lifecycle plus context-compaction/config/permission-change observers; structured pre-tool denial and session context, critical-versus-observer failure semantics, redacted diagnostics/events, plugin cwd, scrubbed env, timeout, bounded I/O, and process-tree cleanup are wired |
| Custom agents | Verified locally | User/project/plugin Markdown roles, namespacing, instructions, base-role isolation, and non-escalating tool restrictions |
| Hot reload | Verified locally | Commands/completion, skills, agents, hooks, and MCP runtimes validate before live replacement |

## 10. Subagents And Work Isolation

| Capability | Ash status | Required production behavior |
|---|---|---|
| Spawn subagent tool | Verified locally | Real bounded provider-backed Ash loop, persisted reports, background execution, cancellation, and start-time inheritance of the parent permission mode plus managed/session/persistent rules. Direct children remain leaves by default; an explicit user-owned depth increase enables the dedicated orchestrator role, which receives bounded `delegate_agents` but never unrestricted recursive `spawn_agent`. The default execution boundary remains in-process, while optional config-backed subprocess execution serializes durable task/config/policy plus only selected provider environment into a scrubbed child that rebuilds the provider there; both ordinary and nested subprocess regressions prove the parent provider factory is not reused. Direct foreground child `ASK` decisions broker through the active TUI or explicit runtime approval callback, including the subprocess approval channel, while autonomous workers persist attempt-scoped approval requests for later operator resolution and direct foreground headless workers still fail closed when no broker exists. |
| Parallel agents | Verified locally | Atomic DAG submission, dependency-ready dispatch, bounded retries, foreground/background operation, restart recovery, independent child sessions/workspaces, durable graph-wide token and USD ceilings, safe foreground approval brokerage, and a durable asynchronous approval inbox for background/queued DAG workers. Opt-in orchestrators can synchronously expand one bounded child DAG with durable parent lineage; depth, direct-child count, global concurrency, budgets, and cascade cancellation remain enforced. Approval responses are single-resolution, task/attempt/owner/digest correlated, cancellation-aware, and stale requests are retired before retried attempts can run. |
| Agent status/output | Verified locally | Live basic and full slash status with durable task identity, token budgets, and USD cost usage; top-level persisted status/report/message inspection; completed background reports are also persisted into the owning parent session at the next safe model boundary without starting a surprise model turn. |
| Agent messaging | Verified locally | Typed SQLite IPC is persisted and inspectable; running workers consume steer/stop messages, acknowledge delivery, enforce pending-message backpressure, and use correlated `approval_request`/`approval_response` messages for asynchronous child permissions. Background completion handoff persists bounded, JSON-quoted, explicitly untrusted worker evidence into parent history before acknowledging IPC, preserving at-least-once delivery across coordination/history-store failures. |
| Role tool policies | Verified locally | Read/search baseline, coder-only scoped edits, sandbox-required tester commands, leaf workers without delegation, and a dedicated orchestrator role whose only agent-creation surface is bounded synchronous `delegate_agents`; nesting remains flat by default and repository config cannot raise the user-owned depth/child limits. |
| Worktree isolation | Verified locally | Clean-lead precondition, locked `ash-agent/*` branches, exact branch/commit verification, conflict-safe dependent merges, bounded commits, deterministic cleanup, explicit full-branch squash/discard, and Ash-owned storage-root/worktree inode pinning carried into the worker `SafetyGuard` and sandbox. If a concurrently hostile same-account host process redirects the destination pathname during external `git worktree add`, Ash revalidates after Git returns and refuses the lease before any worker execution; Git may already have written to the redirected host path because the Git CLI exposes only a pathname destination, so that host-side race is not claimed as a strict same-principal namespace guarantee. |
| Result consolidation | Verified locally | Foreground DAG calls return typed terminal results and errors plus evidence-linked synthesis, bounded summaries, workspace-relative path evidence, cross-agent claim-conflict detection, and durable graph-consolidation artifacts |
| Agent steering/stop | Verified locally | In-process stop, persisted stop, atomic graph cancellation with active-turn revocation, parent-lineage cascade cancellation for nested work, live steering at safe iteration boundaries, delivery state, and report-based resume; isolated changes must be applied before continuation. |

## 11. Automation And Integration

| Capability | Ash status | Required production behavior |
|---|---|---|
| One-shot prompt (`ash -p`) | Verified locally | Session-aware one-shot mode with meaningful exit codes |
| JSON output | Verified locally | Machine-clean single terminal completion objects with normalized usage and structured error objects; schema failures emit only the structured error |
| Streaming JSONL | Verified locally | Typed token, reasoning, context, usage, tool lifecycle, completion, and structured error events; schema-gated turns defer `turn.completed` until validation so a failed contract cannot publish a premature success terminal |
| Stdin prompts | Verified locally | Piped stdin and `-p -` enter machine-clean one-shot mode |
| CI mode | Verified locally | `--ci` disables interactive prompts/ANSI and defaults one-shot output to stream-json |
| SDK/library API | Verified locally | Async create/prompt/steer/session/lifecycle/delegation API with explicit subagent provider injection and normalized usage independent of the TUI |
| JSON-RPC server | Verified locally | Authenticated HTTP `/rpc` exposes the SDK-backed JSON-RPC 2.0 adapter with requests, notifications, bounded batches, strict JSON parsing, bearer auth, rate limits, payload limits, a 64-request in-flight ownership budget, duplicate in-flight request-ID rejection, and cancellation. Ash does not advertise a standalone JSON-RPC stdio server; ACP owns the supported stdio host-integration contract. Direct `/v1/turn` and SSE turn routes have a separate default 16-turn admission budget while steering remains available at capacity. |
| HTTP server | Verified locally | Bearer auth, rate limits, lifecycle, session/turn/steering routes, live SSE events, cancellation, safe CLI binding, and mandatory TLS for non-loopback bearer-token transport |
| IDE/ACP integration | Verified locally | Official ACP Python SDK v1 over bounded JSONL stdio; initialize/new/load/list/close/prompt/cancel plus durable fork/resume lifecycle, durable message and redacted tool replay, permission requests, text/resource links, ordered bounded inline image prompts, tool/usage streaming, editor-supplied stdio/HTTP/SSE MCP, isolated runtimes, and official-client plus shipped-process wire tests. Fork (an ACP unstable capability) creates a durable independent child while preserving the parent runtime, rejects unfinished source turns and prompt/fork races, reserves session capacity and exact IDs before publication, confines source/resume ownership to the requested workspace, and rolls back only provably untouched unpublished children; resume attaches an existing durable session without replaying prior transcript updates. ACP images are validated through Ash's canonical PNG/JPEG/GIF/WebP contract, limited to 5 MiB each / 10 MiB per prompt, passed as native provider image blocks in protocol order, rejected before provider I/O when the negotiated model lacks vision, and stripped of raw bytes before session persistence. Audio/embedded context, session delete, extra directories, modes, terminal/filesystem callbacks, and registry publication remain unadvertised. |
| Remote-agent/A2A integration | Verified locally | Official A2A SDK/spec 1.0 Agent Card, JSON-RPC and HTTP+JSON routes, bearer auth, rate limits, a default 16-task in-flight executor budget, durable SQLite tasks and project-scoped context/session mapping, text artifact streaming, polling/get/list/cancel, CLI inspect/send, trusted configured delegation tools, bounded I/O, origin pinning, mandatory TLS for non-loopback serving, and official-client end-to-end tests. Push notifications, files/data, extended cards, gRPC, signed-card verification, and OAuth/mTLS remain unadvertised. |
| Managed LSP | Verified hosted | Trusted, lazy per-root LSP 3.18 stdio clients whose existing workspace root identity is snapshotted at client construction and required again at process launch while descriptor-scoped cwd protection covers later swaps; built-in autodetection resolves only host-installed servers, while a trusted `.ash/lsp.json` may explicitly opt into a workspace-local executable; negotiated full/incremental sync and UTF positions; push/pull diagnostics; hover, definition, references, implementation, symbols, call hierarchy, prepare-rename, advisory rename WorkspaceEdits, and advisory code actions; WorkspaceEdit paths/resource operations are normalized to workspace-relative data, unsafe/ambiguous edits fail closed, LSP commands are reported but never executed, `workspace/applyEdit` remains refused, and framing/documents/results/stderr/process cleanup stay bounded. Real conformance against pinned Microsoft **Pyright 1.1.414** proves initialization, hover, definition, and diagnostics through Ash's actual manager both locally and in hosted CI, while broader multi-vendor LSP coverage remains unclaimed. |
| Durable scheduler | Verified locally | Trusted one-shot, interval, and timezone-aware cron prompts; corruption-safe SQLite journaling (WAL on fixed SQLite runtimes, rollback-journal fallback on affected versions); atomic workspace-scoped multi-worker claims; per-job overlap prevention; renewable leases; long-lived workers detect replacement of an existing workspace inode and require restart, while Ash's default unattended prompt subprocess carries the pinned workspace identity through descriptor-scoped launch; isolated process termination; bounded timeout/token/output; misfire/coalescing and DST contracts; terminal crash recovery; CLI/SDK/model tools; read-only doctor checks; worker-liveness diagnostics; installed-wheel smoke coverage |

## 12. Reliability And Operations

| Capability | Ash status | Required production behavior |
|---|---|---|
| Structured logging | Verified locally | Human stderr logging is centrally secret-redacted and terminal-safe; `ASH_DEBUG=1` additionally writes bounded JSONL records to a private descriptor-anchored `~/.ash/logs/ash.jsonl` sink with size rotation/retention and session/turn/tool-operation correlation IDs; debug bundles remain bounded and privacy-redacted |
| Telemetry | Verified locally | No outbound telemetry; `ash metrics` exposes aggregate local-only token, cache, session, and cost metrics |
| Error taxonomy | Verified locally | Shared config/provider/tool/policy/sandbox/context/storage/output classifier is wired into headless/CI errors, structured-output validation, interactive slash commands, imports, model switches, and normal turn failures |
| Graceful shutdown | Verified locally | Providers, MCP clients, command trees, background agents, SDK, and servers close deterministically |
| Database migrations | Verified locally | Schema version table, transactional ordered migration, future-version refusal, and backups |
| Corruption recovery | Verified locally | Read-only integrity diagnostics plus validated backup and pre-restore preservation |
| Offline test suite | Verified locally | Session-wide test isolation establishes a synthetic HOME/USERPROFILE/XDG/AppData profile before collection, isolates global Git config, and blocks non-loopback Python DNS/socket connections while preserving loopback/Unix-socket integration tests; the complete local suite passes under those guards without live-network or real-home dependencies |
| Cross-platform CI | Linux hosted evidence; Windows runtime pending | Linux runs the full suite on Python 3.12 and a compatibility slice on 3.13/3.14 for ordinary pushes, PRs, and tag-driven release CI. Scheduled and manually dispatched CI run the full suite for all three Linux versions. Required Linux native sandbox, Docker, LSP, MCP, browser, PTY, and packaging lanes remain; Linux full E2E still tests Explorer. The native Windows wheel lane verifies installation, version, help, and fail-closed refusal, not runtime support. Full macOS 3.12/3.13/3.14 coverage at `898a92d` (run `42565068372`) is historical, not current support or an acceptance requirement. |
| Packaging CI | Verified hosted | The hosted quality gate builds an sdist, rebuilds a wheel from that fresh sdist, smoke-installs both wheel and sdist in clean environments, exercises minimal CLI/import/config/trust/repo-map behavior and missing-extra handling, and smoke-runs the installed wheel under Python 3.14 |
| Security tests | Verified locally | The bounded supported-host/path-bypass review is closed. Command bypass coverage includes shell-expanded destructive options, dynamic executables, common process/shell wrappers, entry-time workspace identity pinning plus descriptor-anchored POSIX cwd race regressions across foreground/background command, direct/scoped sandbox execution (including nested cwd after whole-workspace replacement), direct Git, patch, managed worktree Git, LSP, MCP stdio, durable automation, command-hook execution, direct executable-plugin launch, and repository-map Git-ignore evaluation. Ash-owned read-only Git disables pagers/fsmonitor/signature verification/external diff/textconv, discovers effective clean/smudge/process filter driver names (including trusted user-global includes), shadows executable filters to no-op command-scope values, pins the worktree to the selected workspace, and rejects repository-local/worktree config that redirects attributes, excludes, diff ordering, mailmap, or includes through host paths while preserving system/global user policy. Sandboxed Git now carries the original pinned cwd inode through the sandbox manager instead of re-snapshotting a replaced nested cwd. Repository-map `check-ignore` performs the same local/worktree provenance check before Git ignore evaluation; malformed or repository-controlled external ignore/include policy fails closed rather than shaping model context from host files. Ash-managed agent worktree Git uses a scrubbed environment, an Ash-owned empty hooks directory for every operation, disabled fsmonitor/signature/external-diff/textconv behavior, the original repository/cwd identity across config preflight and mutation, and fails closed when local/worktree config defines executable filters, merge drivers, diff helpers, local includes, or host-path indirections. MCP stdio launch resolves every bare command to an absolute host executable before spawn while excluding its trusted cwd/source/current workspace from PATH shadowing; explicit relative project commands are canonicalized against the pinned project source root when no cwd is declared, and manager/client share the same resolver and cwd identity. Linux Bubblewrap requires security-supported 0.12.0+, a private user namespace with nested-userns creation disabled, descriptor-bound workspace/extra mounts, and a minimal `/etc` compatibility set that excludes host machine identity; safe autonomous execution and safe executable-plugin runtime additionally require Docker-backed aggregate CPU/memory/PID containment while native backends remain approval-gated, and hosted Linux Docker E2E verifies the real cgroup ceilings. Docker executable-plugin code requires descriptor-anchored immutable capture from the discovered plugin inode, is streamed into an Ash-owned daemon volume mounted read-only at runtime, and fails closed instead of falling back to a live host bind when anchored capture is unavailable; ordinary Docker workspace binds remain daemon-resolved host paths, while concurrent replacement by an independently hostile same-account host process is explicitly outside Ash's supported local application boundary. Descriptor-scoped custom-command reads reject post-validation link swaps; whole-workspace replacement is rejected across normal turns, scoped I/O, project memory, REPL workspace-aware commands, MCP reload/reconnect, executable-plugin runtime reload, live project-instruction refresh, read-only Git multi-stage preflight, repo-map Git ignore evaluation, and managed worktree Git orchestration. Mixed-generation A→B→A regressions additionally reject transient project hook config and bind discovered plugin manifests to their plugin-root inode, skill metadata/resources to the discovered package inode, custom-agent instructions and custom-command templates to their source-file inode, trusted project MCP configs to their source-root identity, and trusted project LSP/A2A config reads directly to the runtime's pinned workspace guard; built-in LSP autodetection no longer treats executable workspace dependencies as installed servers without explicit trusted project configuration; tool/event redaction covers assigned/header secrets, supported provider keys, GitHub/Slack/Stripe bearer credentials, and complete or chunk-split PEM private keys, including background-process streaming and durable runtime-event replay. No additional P0-P2 defect was confirmed in the final native-mount, Docker bind/cwd, launch environment/PATH, or nested-caller downgrade sweep beyond the plugin resource-containment and sandboxed-Git cwd-identity defects fixed in this phase. |
| Performance tests | Verified locally | Lightweight CLI import graph and installed version startup are regression-tested under one second; bounded large-repository memory indexing is covered by a 170-file offline benchmark; long-session memory proves 1,000-file indexing plus 20 exact-recall rounds with bounded indexing and sub-50 ms recall; cached transcript redraw tests prove only changed Markdown is re-rendered and enforce generous latency ceilings for both a 200-entry interactive transcript and the 1,000-entry bounded history |
| Compatibility policy | Verified locally | Config, session, and plugin manifest schemas are versioned with future-version refusal, minimum-version enforcement, and plugin deprecation notices |

## Delivery Gates

1. **Foundation:** clean install, package layout, config, credentials, doctor,
   lifecycle, test isolation, CI.
2. **Safe core:** canonical provider events, policy engine, sandbox wiring,
   process control, file/search/patch tools, interrupt handling.
3. **Context and sessions:** budgeting, compaction, instructions, checkpoints,
   session picker/fork/rewind/export.
4. **CLI/TUI:** full editor, command registry, status/diff/approval views,
   headless JSON modes.
5. **Extensibility:** real MCP, skills, plugins, hooks, custom commands.
6. **Agents:** provider-backed subagents, worktrees, status/steering/consolidation.
7. **Release:** cross-platform CI, packaging artifacts, security/performance tests,
   documentation that matches verified behavior.

## Overall parity verdict

Ash is now a **production-worthy, first-class local-first terminal coding
harness within its documented scope**. The hosted evidence required for P5 and
the PTY/browser portions of P7/P8 passed on 2026-10-10. The 0.4.0 release
closes M1/P0 and the final P7/P8 publication claims within that scope. Its
release workflow reruns the CI gate and verifies the tag-matched artifacts
before publication; see the evidence record above.

Current comparators also cover materially different product categories:

- OpenClaw is a gateway product with many chat channels, multi-agent routing,
  mobile nodes, media/voice surfaces, a browser Control UI, dozens of providers,
  and plugin channels. See its [official feature list](https://docs.openclaw.ai/concepts/features).
- Hermes combines a terminal TUI with remote deployment targets, messaging
  channels, self-improving memory/skills, web backends, and parallel delegated
  work. See the [official repository overview](https://github.com/NousResearch/hermes-agent).
- OpenCode, Claude Code, Codex CLI, Gemini CLI, and Aider each document mature
  combinations of agent profiles, provider ecosystems, IDE/remote or web
  surfaces, extensions, review/checkpoint workflows, and/or voice/media that
  Ash does not provide as a single product. See the [OpenCode agents](https://opencode.ai/docs/agents/),
  [Claude Code extension model](https://code.claude.com/docs/en/features-overview),
  [Codex CLI overview](https://developers.openai.com/codex/cli/features),
  [Gemini CLI feature index](https://geminicli.com/docs/), and
  [Aider feature overview](https://aider.chat/).

It is still not truthful to claim literal feature identity "in everything" with
products whose scope includes hosted gateways, large public marketplaces,
desktop/mobile clients, messaging/channel ecosystems, or general remote
computer-use infrastructure. Those differences are explicit scope boundaries.
Within Ash's mission—terminal-first coding, agent/runtime safety, provider and
protocol interoperability, browser-assisted coding workflows, plugin
lifecycle, observability, packaging, and supported-host production
operation—the final audit no longer identifies a material blocker to calling
Ash first-class and production-worthy.
