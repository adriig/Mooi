# Context

Full product vision of Mooi: what it is and is going to be. Apply it to **every** request: design, name and
structure each change for the whole platform described here. Never build something that blocks or
contradicts a capability below.

The vision runs ahead of the code: many capabilities are not implemented yet, and existing ones may differ
from it. Where they differ, this context wins over the current implementation (see *Source of truth*).

## What Mooi is

- An AI-native **development platform**: take a GitHub project from first prompt to dev preview, production
  deployment and backups, driven by coding agents (Claude Code, Codex).
- Desktop and mobile application (responsive web, mobile shell). Enterprise-grade, startup-modern: awesome
  design, excellent by default in every aspect.
- Multi-user, multi-tenant: users and tenants are fully isolated; every resource is owned and access-checked.
- Engineering bar: efficient, scalable, maintainable, secure, built on proven design patterns.

## What Mooi is not

- Not a single-provider wrapper: providers are pluggable behind one compatible contract.
- Not tied to one hosting target: production and backups work on any platform the user describes.
- Not a public host for dev previews: previews are reachable only through Mooi.
- Not a secret store in Git: development, production and backup variables never reach the repository.
- Not nested virtualization: dev deployments run on the host Docker engine, isolated by network and naming.
- Not two parallel systems for UI and chat: both converge on one mechanism (see *Core principles*).

## Core principles

- **Convergence**: every capability is reachable from UI buttons *and* from the chat; both run the same
  low-level operation. Changes made from one side appear live on the other (deployment setup, variables,
  KPIs, files, status).
- **Real time everywhere**: agent activity, file changes, context/limits KPIs, deployment progress and logs,
  production and backup status stream live to every connected device.
- **Agent writes once, platform reuses**: an LLM turns a free-text description into a deterministic,
  tested script; later runs execute that script without the LLM.
- **Dev ↔ local ↔ production compatibility**: any deployment setup works in Mooi dev sessions, in local
  sessions without Mooi (e.g. Claude Code directly) and in production. Setup prompts enforce it.
- **Isolation by default**: sessions, deployments, tenants and secrets never overlap or leak.

## Identity and projects

- Sign in with Google. Link a GitHub account to list public and private repositories.
- A user can link a Google account for Analytics, separately from sign-in, to connect read-only Google
  Analytics 4 and Search Console properties to projects.
- Signed-in devices stay signed in while used: a 30-day sliding refresh token in an `HttpOnly` cookie is
  renewed on every use; 30 days without use requires signing in again.
- Add repositories to Mooi as projects; iterate on them from there.

## Development sessions

- Many sessions per project, technically independent: each has its own branch and its own repository copy
  (worktree/clone), so features progress in parallel without interfering.
- Chat UX like Claude Code / Codex. Supported providers: **Claude**, **Codex**, **Antigravity** and **OpenCode**.
- Live view of what the agent does and of changed files on the session branch.
- **Message queue**: messages sent while the agent is busy (a turn, a compaction, a deployment start) wait
  in the chat's queue, kept by the platform and shown live on every device. Each turn's end delivers the
  next one, in order, until the queue is empty, even with no device connected. Queued messages can be
  edited or removed until they go out; stopping a turn keeps the queue, and a failed session holds it until
  it reconnects. Same in development, production and backup chats.
- **Work planning is decided in the session**: creating a session never plans work. Whatever the user asks
  in a plain session, its agent decides whether it is a single task (done right there), a feature, a defect
  or debt, and records the last three on the project's software factory (see *Software factory*) through
  the same platform API as the Planification and Board views.
- Provider integration through **adapters** behind one provider-agnostic API: a provider may offer
  several (Claude: **Claude SDK**, the default, and **Claude CLI**, which drives the Claude Code CLI
  natively; Codex: its SDK; Antigravity, which ships no agent SDK: one adapter, **Antigravity CLI**, which
  drives the `agy` CLI natively through its headless stream-json mode; OpenCode: **OpenCode CLI**, driven
  through ACP with an OpenCode Console API key). Each adapter supports every session
  feature (streaming, questions, interrupt, compaction, model/effort, context and limit KPIs) in its own
  way; a session picks one with its model and effort and keeps it.
- A **Files** tab, always visible in a development session: a project view of the session's working tree
  (folders of folders, search, changed and unsaved markers) beside a plain-text editor. Saving writes into
  the session's own workspace, so edits show up live in Changes and travel with the merge; a save names the
  revision it read, so a concurrent agent edit is reported, never overwritten. Desktop shows tree and editor
  side by side, phones show them one after the other.
- KPIs per session and provider account: context size, session limits, weekly limits, other usage metrics.
  The account page shows every provider account's plan limits at a glance, with no session open: what is
  left in each window (5-hour, weekly, per model group) and when it resets, kept live by open sessions;
  providers billed per use say they have no plan limits.
- Model and thinking-effort selection per session.
- Each development session maintains an editable **Suggested commit message** based on what the user
  requested and what the agent actually changed. It is refreshed after productive turns and pre-fills
  the clean merge dialog only while it still matches the working tree. Account preferences enable or
  disable it and choose English or Spanish; they follow the user across devices.
- A **Trace** tab, like Langfuse / LangSmith, shows every internal step of the agent: prompts, turns (one
  agent-loop iteration each: an LLM call with tokens, cache and context size, then the tools it requested),
  nested sub-agents, skills, hooks, injected context, compactions and errors, as a live timeline with an
  inspector and usage insights. **Download log** saves the raw agent session logs the trace was built from
  (Claude transcripts and sub-agent files, Codex rollouts, Antigravity stream and brain transcripts,
  OpenCode ACP logs), kept
  for cleared conversations too. Available in development sessions (including the first dev deployment
  setup), production and backup chats, for every adapter.
- Multiple provider accounts, including several of the same provider; sessions of one project may use the
  same or different accounts.
- Provider accounts link by each provider's own sign-in: Claude like the Claude Code app (OAuth2 + PKCE,
  the code Anthropic shows pasted back; a `claude setup-token` token only when operators turn sign-in
  off, and for existing links), Codex by device code, Antigravity like the Antigravity CLI signs in (Google OAuth2
  performed by `agy` itself, the code Google shows pasted back; no API key), and OpenCode with either an
  encrypted API key or an encrypted OpenCode account sign-in (including OpenCode Go subscriptions). The
  account's ACP catalog exposes its available models. The platform alone renews
  Claude's sign-in tokens, so concurrent sessions of one account never race, and live sessions pick up a
  renewed token on their next message; the exception is Antigravity: `agy` renews its own sign-in inside a
  session and the platform stores the renewed bundle for the next one. The platform renews every Claude
  sign-in in the background as Claude Code does, so an account stays signed in as long as the provider
  keeps the grant; an outage never signs it out, and an account the provider did sign out is flagged on the
  account page and signed in again in place.
- **Agentic merge**: merging an outdated branch with conflicts makes the agent resolve them, preserving
  both sides' features.

## Software factory: Planification and Board

Each project plans and builds its work as a software factory: agents design it, the platform runs it.

- **Work items** are of three kinds, and nothing else reaches Planification:
  - **Feature**: work worth several tasks, designed by a session agent acting as orchestrator. It holds a
    spec and its tasks; it lives in the platform. Features are independent of each other: at most a whole
    feature depends on another whole feature, never a task on a task of another feature.
    Its design is also kept in `docs/features/<slug>-<id8>/`: the platform writes `FEATURE.md` with the
    spec and task breakdown at Start and when an applied change request modifies them; each development
    task writes `decisions/<task-key>.md` in its own branch. The platform remains the source of operational
    state; the repository is readable design memory that works without Mooi.
  - **Defect** and **Debt**: a GitHub issue of the project labelled `defect` or `debt` (created when
    missing). GitHub Issues hold only these two kinds, never features; their execution settings live in the
    platform. A single task asked in a session is developed in that session and never becomes a work item.
    Debt is presented as **Improvement**. Open issues without an accepted definition are **NEW** and
    cannot start. **Define** creates or reopens an associated session with read-only repository access,
    scoped permission to update existing tasks belonging to that NEW issue, and an economical
    model/effort selected from the owner's available accounts within quota. The agent
    proposes title, description, validity, acceptance criteria, kind, category and any split or feature
    promotion. Proposals change no issues or create executable work. Define may refine existing tasks
    belonging to that NEW issue through its scoped API; the issue remains non-executable until user
    acceptance moves it to **DEFINED**. Splits create separate issues and promotion uses the feature contract.
    Proposal, acceptance and reopening are revisioned and idempotent; reopening returns it to **NEW**.
    Features bypass NEW. Existing items with complete execution settings remain defined.
- **Project definition and Feature 0**: a new project — no feature items and at most 10 versioned files
  outside `docs/`, `.github/` and root configuration files, detected by the platform and exposed as
  `newProject` on the work list — is defined as a whole before its first feature: the session agent
  receiving the first work request opens the project definition instead of registering a normal feature,
  Planification shows an empty state with **Define project** for projects without items, and existing
  projects offer the same action in their project menu. **Define project** creates or reopens a definition
  session with a strong model (it is architecture work): the agent converses with the user and saves a
  revisioned proposal — vision, architecture, decisions (including the tests policy), an ordered roadmap
  and a complete foundations FeatureDraft. Proposing changes no repository or executable work; only user
  acceptance creates the **Feature 0: Fundaciones** feature with the normal validations and saves the
  roadmap, and reopening allows new proposals without touching what was created. Fundaciones always holds
  a `docs` task writing `docs/VISION.md`, `docs/ARCHITECTURE.md`, `docs/DECISIONS.md` and `docs/ROADMAP.md`
  from the accepted proposal, the technical base tasks (skeleton, structure, dependencies, conventions)
  and, for web applications, an `infra` task preparing the development deployment by following the Deploy
  button's brief exactly, with tests enabled so QA checks the preview; production and backups stay in
  their own chats. A live roadmap panel shows each entry's state (pending, designed with its feature link,
  deployed); **Design next** opens an orchestrator session that designs the next pending entry as a normal
  feature, depending on the previous entry or on Fundaciones, reading the real code and the design
  documents. Every later feature, from the roadmap or not, reads `docs/VISION.md`, `docs/ARCHITECTURE.md`
  and `docs/DECISIONS.md` first when they exist, and respects their decisions or proposes changing them
  explicitly. Contract: `docs/project-definitions.md` (symlink to the packaged resource in `mic-sessions`).
- **Tasks** belong to one feature and carry a title, a category, a description, acceptance criteria, the
  provider, account, model and effort to run with, **auto-merge** (on or off) and **tests** (on or off),
  all prefilled by the orchestrator and editable. Dependencies are blocking and stay inside the feature.
  Categories have fixed colours: UX/UI green, Development yellow, QA blue, Infra/DevOps purple,
  Documentation grey.
- **QA**: enabling tests on a task adds a separate QA task to its feature, blocked until that task merges,
  with acceptance criteria and a different model preselected. Development and QA always use independent
  sessions, workspaces and traces; each session keeps its own provider, model and effort. The deterministic
  platform runner coordinates them autonomously without a supervisor agent or required subagents, including
  when no device is connected. QA starts from the
  integrated default branch and uses its own isolated preview and the existing deployment setup. A development
  handoff may provide a concise summary, next step, changed files, reported verifications, preparation and
  obstacles. These are orientation only: QA independently validates the integrated change against acceptance
  criteria; reported checks and summaries are not proof.
- **Model assignment**: an assignment expert picks each task's provider, model and effort from the user's
  linked accounts and their remaining quota, with ordered fallbacks, so no account runs out of credits. The
  platform checks quota again when a task launches and falls back to the next alternative when needed.
- **Planification** entry in the main menu is one Kanban board of the features, defects and debt of every project
  selected in a dropdown with checkboxes, remembered per user on the current device; the board loads the
  selected projects and each card shows its project. Columns are derived from state, never dragged:
  **NEW** (open defects and improvements/debt whose validity, scope or acceptance criteria are not
  defined; legacy open issues without an explicit definition state are NEW), **DEFINED** (not
  started), **IN PROGRESS** (running or paused; cards flag tasks needing the user),
  **PENDING TO DEPLOY** (all merged, not yet in a successful production deployment; projects without
  production stay here), **DEPLOYED**, newest first, and **CLOSED** (defects and debt closed without
  delivering anything: GitHub's closing reason is `not_planned`/`duplicate` with nothing merged, or their
  item was closed before any task merged; labelled "Closed", newest close first). Closing an issue from
  Mooi records `not_planned`; reopening a CLOSED issue returns it to NEW or DEFINED by its definition.
  DEPLOYED and CLOSED each show at most as many cards as the largest other column (minimum 5), so they
  never grow the board, with a **Load more** button for further pages.
  NEW is always before DEFINED and never contains features. NEW cards offer **Define**, not Start.
  Define creates or reopens a definition session associated with the item, using read-only repository
  access and economical model/effort choices that respect the user's accounts and quotas. In that
  session the user and agent validate the report, clarify scope and verifiable acceptance criteria,
  choose defect or improvement, and decide whether to split issues or raise a feature. The agent
  persists a reviewable proposal without changing issues or executable work; only user acceptance
  applies those changes and moves the item to DEFINED.
  Before acceptance, issues and work items are not changed and subtasks/features are not created.
  Items with existing complete execution criteria remain defined; features never enter NEW. Headers
  show counts in compact pills (`1.2K`). Cards offer Start, Pause or Resume (Start only on DEFINED)
  and show merge commits and, when deployed, the version. A kind filter (All, Features, Defects, Debt) and
  creating defects and debt stay; status filters and factory settings are not on Planification. Phones show one
  column at a time, chosen with one tab per column. Opening an item shows its task breakdown, every task's
  settings, merge commit and deployed version.
- **Merge commit and deployed version**: a development or fix task records its merge commit; a task and
  its item record the **deployed version**, the first production release containing it, set
  deterministically (no agent) when a production deployment succeeds. A rollback keeps the first version and
  flags the card "Not in current release <tag>". An item is deployed when its last development or fix task
  is. Recomputation is idempotent and never fails or delays the deployment; errors are logged and the next
  success reconciles. Legacy done items lacking merge commits, and defect/debt issues closed as completed
  without a Mooi item, show in DEPLOYED as "Unknown version" and are never backfilled. Changes stream live, so
  boards on every device move cards when a deployment finishes.
- **Board tab** (per project and feature): pick a feature and see its tasks as a left-to-right dependency
  graph of coloured nodes. Without opening a task, each node shows and changes auto-merge (robot icon),
  provider and model, and tests. Defects detected by QA appear as fix tasks in red, with a defect icon
  and label; their connections and minimap markers use the same red. Finished tasks get a green check
  and stay where they are.
- **Execution**: **Start** applies to a feature, a defect or a debt item, never to a single task. From then
  on the platform runs it automatically, with no agent orchestrating and no device connected:
  - every unblocked task gets its own new session (one task, one session), within the account's session
    limit; the rest wait in line;
  - a development task ends with its merge into the default branch: automatic (agentic merge on
    conflicts) or by the user, as the task says. The merge closes the task and its session and unblocks
    its dependants;
  - **Pause** prevents new task sessions and automatic merges. Live sessions still save their results
    and recovery snapshots, and the runner keeps reconciling paused items across restarts. **Resume**
    merges pending completed tasks with auto-merge enabled before their dependants can start;
  - a QA task checks the default branch with everything merged, using its own isolated preview and the
    existing deployment setup for web applications, and reports an independent result against its acceptance
    criteria. It keeps exploration within that scope. One delivery may group up to 20 reproducible in-scope
    product findings, prioritized and each with criterion, reproduction, expected and observed behavior, and
    redacted evidence. Every finding creates its own red fix task with no QA of its own; the QA task depends on
    all fixes and runs again only after all have merged. Stable delivery and finding IDs make retries idempotent;
    one delivery consumes one correction round regardless of finding count. Legacy single-defect reports remain
    supported. A QA block caused by access, credentials, capacity or infrastructure is reported separately,
    creates no fix and consumes no correction round; it waits for attention. Legacy generic blocked reports
    remain supported;
  - a defect or debt item closes its GitHub issue when its work merges;
  - the runner acts with the user's own **factory credential**, never the browser sign-in that pressed
    Start: one per user, labelled "Mooi Software Factory" among their sign-ins, reused by every item,
    renewed only server-side and kept alive while the user has running or paused items. Start and Resume
    issue it (a new one once revoked); signing out of a device leaves it alone, while signing out
    everywhere, an administrator's sign-out and a ban revoke it, and the runner then pauses the affected
    items with a visible reason until the user resumes them.
- **Factory settings** (per project, from the Board or the chat): the quota percent from which an
  account is spared (default 85%), the sessions a task may lose before it waits for the user (3), the
  fix-and-check-again rounds after a failed QA (3; 0 hands every failure to the user) and the agentic merge
  attempts on conflicts (2; 0 leaves conflicts to the user), the context percent that triggers a handoff to a
  new session (`contextHandoffPercent`, 20-90, default 60) and the consecutive turns or segments without
  progress before a task waits for the user (`stallTurns`, 1-10, default 3).
- Managed from UI or chat (session agents use the same platform API); changes stream live to every view.
- **Change requests on ongoing features**: the user or their chat queues a durable textual request without
  pausing the feature. At a safe point (no task merging or resolving conflicts), the deterministic runner
  opens one analyst session using the first unfinished task's assignment and ordered alternatives. It counts
  against normal session limits; existing tasks continue, while new task launches wait during analysis.
  The analyst works from the default branch, reads code but never writes it, and stages spec edits,
  edits/deletions of planned or queued tasks, and new delta tasks through the existing work API. The API
  rejects changes to completed or active tasks with 409, including indirect changes through QA/dependencies.
  Proposed edits are durable and applied atomically on the analyst's final report. Scope changes or rework
  of completed tasks require an explicit user decision on a textual proposal; acceptance starts a fresh
  analyst with permission for that proposal, rejection closes the request. Completed work is preserved and
  any rework becomes delta tasks. Requests, analysis, proposals and decisions live in mic-mooi and travel
  in `work.item` events; user and agent routes share the same operations. Analyzing requests whose sessions
  disappeared return to queued, including after restart and while the feature is paused.

### Unattended continuity

All of this is deterministic runner code, never a supervisor LLM (only the change analyst is a one-off agent
session). State is durable in the platform, never only in runner memory, and new states and reasons show live
in Planification, the Board and the task editor.

- **Context handoff**: when a task's session passes `contextHandoffPercent`, the runner asks the agent for a
  checkpoint (state, next step, files), saves the recovery snapshot and continues the task in a new session
  restored from it. A handoff starts a new **segment** of the same attempt and consumes no attempt. Past the
  threshold plus 15 points with no checkpoint, the runner cuts the session and hands off from the last snapshot.
  The checkpoint uses `outcome: continue`; the request, segment count and snapshot segment are durable.
  Handoffs never interrupt merging, conflict resolution or review. The next brief includes the previous handoff.
- **No-progress detection**: when `stallTurns` consecutive segments or turns end with an unchanged snapshot
  revision and no result, the task moves to attention with reason "No progress".
  Unchanged recoverable content reuses its snapshot revision; context continuations retain the consecutive
  stalled segment count across runner restarts and show "Sin progreso tras N tramos" when the limit is reached.
- **Automatic continuation**: a turn that ends without a task report (`done`/`passed`/`defect`, `continue` or
  `blocked`) never sends the task to attention by itself. After saving the end-of-turn snapshot, the runner
  counts the turn against `stallTurns` (an unchanged revision is one more turn without progress, any change
  restarts the count) and queues a continuation in the same session that tells the agent to keep implementing
  and to report one admitted outcome. Count and pending continuation are durable (`contextHandoff:
  continuation`) and each turn end is counted and continued once; a restart before delivery resumes it as a new
  segment of the same attempt, a paused item continues on Resume, and the task shows as continuing, never as
  needing the user. A snapshot that cannot be saved, or reaching `stallTurns`, moves it to attention
  ("No progress: sin resultado de tarea tras N turnos...").
- **Cross-verification**: a development `done` with no real changes against its base is rejected: the agent is
  warned once, then the task moves to attention. Reported files that did not change are noted in the handoff.
- **Quota pause and resume**: when a running session hits the provider limit, the runner saves a snapshot, closes
  the session and leaves the task queued as "Waiting for quota until HH:MM". It relaunches by itself from the
  snapshot on the first alternative with quota, or when the window resets. Only each adapter's structured quota
  signal (the provider's error code/type) or the account's exhausted windows pause a task; context limits and
  transient rate limits never do. Without a known reset the wait gets a concrete, durable retry instant with a
  growing, capped backoff (5 minutes up to 1 hour), retried even for accounts that report no usage, and reset by a
  successful turn.
- **Runner credential**: Start creates or reuses the user's own authentication session labelled "Mooi Software
  Factory", independent of any browser. Signing out on a device does not stop the factory; signing out everywhere,
  revoking it, or an admin ban pauses the items with reason "Credential revoked".
- **Change requests**: the user (or the chat) queues a free-text request on a running feature. At a safe point
  (no task of the feature merging) an analyst agent adjusts the spec and the unstarted tasks and adds delta tasks;
  it never rewrites finished tasks. If the scope changes, the proposal waits for user confirmation.
- Each operation has a user route and a mirror under the session agent API, and publishes live `work.*` events.

### Task handoffs and recovery

- A development result is durable task metadata, not only runner memory. Its compact handoff records the reported
  outcome and summary, next step, changed files, verifications, preparation and obstacles. QA receives the
  integrated commit SHA and bounded handoff through its task context; a legacy task without structured handoff
  remains runnable, but missing evidence is stated as unavailable and is never inferred.
- The runner saves revisioned recovery evidence at a reported handoff/final result, at the end of each agent turn,
  and before normal workspace removal. It includes eligible local commits and unpublished workspace changes, but
  does not push. Recovery v1 stores a filtered synthetic commit and manifest outside the repository, scoped by
  user-ownership scope, project, work item, task and attempt. It excludes ignored files, Git configuration, credentials,
  secret-bearing content and unsafe paths; symlinks are rejected. Recovery bundles and host-local paths are not
  exposed in agent handoffs or API responses. Snapshots are validated, revisioned and restored only into a clean
  workspace at the recorded branch and base; active consumers hold a lease against cleanup.
- A development task reporting `blocked` records a structured, revisioned blocker handoff (kind: product work or
  missing platform capability, cause, next step, obstacles, files, verifications, preparation); legacy summary-only
  reports still work. The task editor, item dialog and Board show it while the task is in attention. Retry, Resume and
  later reports merge into a new revision and never erase it. Only an active product blocker offers **Create
  follow-up issue** (user route and agent mirror): one NEW defect/debt issue prefilled from the handoff, linked to the
  task by a stable marker, idempotent across retries; it creates no item, assignment or quota data and starts nothing.
  Contract: `docs/factory-blockers.md`.
- A recovered session is a new session with its own selected provider runtime and trace. The platform restores
  only the last successfully saved snapshot and compact result; it does not resume another provider's runtime.
  Abrupt failure guarantees only the latest snapshot already saved. If evidence is absent, invalid, incomplete,
  mismatched or unsafe, the task moves to attention with a reason; the runner does not relaunch from a clean
  checkout or claim that unsaved work was recovered. Finalized task recovery is retired; abandoned recovery
  revisions have bounded retention, while an active consumer is never deleted underneath.
- Context handoffs, quota pauses and revoked-credential pauses reuse this recovery: the new session is restored from
  the last saved snapshot as a new segment of the same attempt, under the same rules.
- This recovery contract complements debt #31, which owns compacting general briefs and removing duplicated
  brief content. It does not duplicate that work or depend on its merge order; task-specific handoff and recovery
  remain compatible with old reports and legacy tasks.

## Development environment variables

- Project-wide, shared by all sessions of the project, propagated live (a variable set from one session is
  instantly available to all others).
- Managed from UI or chat. Sensitive: stored by the platform, never committed.

## Dev deployments (web applications)

- Deploy a session's code to an isolated Docker environment on the host engine (no nested virtualization,
  no performance loss), on an isolated network.
- Many instances at once (one per feature/session): free ports and volumes are detected to avoid overlap.
- Preview embedded in Mooi with mobile and desktop views. Web applications only; other project types can
  still be iterated without previews. On wide screens the preview can be docked on the right, beside the
  session's other tabs, in a resizable split remembered on the device.
- Exposed only through Mooi's secure reverse proxy; no other access path.
- **First deploy**: a dedicated setup prompt goes to the chat to prepare the project. Resulting setup must be
  compatible with Mooi dev sessions, local runs without Mooi and production deployments. Deploy runs
  directly only once that setup passed its test; a Compose file already in the repository is not enough.
- Deploy, stop, configure through buttons or chat; the chat knows the deployment prompt, so setup from chat
  equals setup from the Deploy button. Build/run logs and progress stream live.
- After workspace code changes, the active preview refreshes automatically by rebuilding its deployment;
  agents and tools must not trigger separate automatic restarts or deploys themselves.

## Production deployments

- A project starts unconfigured. First **Deploy** asks how to deploy, in free text: local, VPS, AWS, GCP,
  any platform, or several targets at once (e.g. a VPS and GCP together).
- This opens a chat with a platform prompt: the agent never deploys with its own tools; it writes a
  deterministic deployment script, tests it with a real deployment and iterates until it works. From then on
  the Deploy button runs that script directly, without an agent; the chat suggests clearing itself.
- **Isolation**: production never collides with any other deployment of the repository or the target (dev
  stack, local tooling, other stacks): own files under `deploy/production/` and production-specific runtime
  names (Compose project, volumes, networks, images, directories, cloud resources).
- **Releases**: create releases from the menu, including from the latest default branch; only releases are
  deployed. A chat test deploys a new release when it just committed repository changes, otherwise the
  deployed release or, before the first deployment, the latest release (created when none exists).
- **Platform files** (managed by Mooi, never committed, since they reveal the real infrastructure):
  `deploy.sh`, `status.sh` (live status of every target) and `DEPLOYMENT.md`, the natural-language manifest
  agents read to change the deployment later; all kept consistent with every change.
- **Repository files** (committed only when the target needs them): e.g. a production Compose file reading
  env variables, holding variable references, never values.
- **Production variables**: values stored only in the platform; set manually in their menu or by the chat;
  both views stay in sync. Stored values that neither the deployment scripts nor the backup scripts read
  are flagged as unused and preselected for removal.
- An open production chat can be reused to change or fix the deployment.

## Backups

- Same flow as production: describe the backup in free text, the agent writes and tests a script, the
  platform reuses it.
- Each backup carries a timestamp and the release it belongs to.
- Restore into production and into sandbox (disposable, isolated) environments.
- Buttons and chat converge; changes appear live in both.

## Analytics

- An **Analytics** entry in the main menu (Workspace section) opens the analytics of a web-application
  project, picked from a project selector remembered on the device, for its production app only; private
  development previews are never measured. It reports traffic, clicks and search positioning.
- The built-in Mooi tracker is the default source. A small script installed in the production app sends
  page views and clicks using a per-project public site key. It is cookieless, respects
  `navigator.doNotTrack` and Global Privacy Control, and uses a daily-rotating salted visitor hash so
  visitors cannot be tracked across days. IP addresses and user-agent strings are not stored.
- Users may also connect Google Analytics 4 and Google Search Console through their linked Google account.
  These integrations use read-only OAuth scopes and encrypted tokens. Search Console reports queries and
  pages, impressions, clicks, click-through rate and average position.
- The page provides overview and traffic/click reports, live visitors, date ranges and source-specific
  sections for the Mooi tracker, GA4 and Search Console, with explicit empty and partial setup states.
- Analytics diagnostics retain immutable, authorized project/range evidence for the tracker, GA4,
  Search Console, tracker AI referrals, historical prompt visibility runs and SEO/GEO audits. Each
  source keeps its status, actual period/timezone, retrieval date, coverage and execution provenance;
  missing or failed sources never mean zero. Generation state and structured results persist across
  restarts and stream on the owner's live channel. Findings cite saved evidence, recommendations give
  justified priorities/actions/verification, and general suggestions stay separate. Evidence collection
  is read-only: it never changes configuration, reconnects accounts or starts GEO runs or audits.
  Generating a diagnosis uses linked provider accounts through their existing adapters, factory quota
  eligibility and ordered account/model fallback, while holding a headless slot of the account session
  limit. It creates no visible session or new credentials. Generation is structured and checked against
  saved evidence before publication; unavailable accounts/quotas, invalid output, agent failure, partial
  coverage and no data are explicit retryable or terminal states. The user API and session agent API
  expose the same create, list, read, collect and generate operations, with owner/project authorization
  and live `analytics.analysis` updates. Hostile content in source data is untrusted input. Diagnosis
  never launches GEO runs, audits, reconnections, project edits or automatic recommendations.
- **GEO** includes AI-referral traffic from tracker visits; AI visibility monitoring that runs tracked
  prompts through the user's already linked provider accounts, manually or on a weekly schedule, while
  respecting account quotas; and an on-demand SEO & GEO audit of production sites. Audits check AI crawler
  access and site discoverability, return scored findings with suggested fixes, and **Fix in a session**
  opens a development session with the finding's fix request. **Propose with AI** in Manage AI visibility
  suggests brand terms, competitors and tracked prompts from a bounded, read-only crawl of the public
  production site (production targets only, an explicit choice when they name several sites; public
  addresses, robots.txt and page/byte/time/redirect limits enforced; pages consulted, date and coverage
  shown; web content is untrusted data). Generation uses the user's linked accounts through their existing
  adapters, factory quota eligibility and ordered fallback, holding a headless slot of the account session
  limit; every item must cite verbatim quotes of the consulted pages: brand terms appear there, competitors
  only with a name, domain and competitive relationship stated there (never mentions, partners or
  suppliers; an empty list with its explanation otherwise), prompts are editorial proposals, never observed
  queries. Proposals are a reviewable draft saved only on explicit acceptance of the reviewed selection,
  which is additive, atomic, idempotent and revision-checked (a concurrent change asks to review the
  current version) and never removes or alters existing entries, prompt ids/order/states or the weekly
  schedule. Neither generation nor acceptance starts runs, audits or schedules; UI and chat share the
  operations and saves stream live.
- Analytics setup, configuration and reports converge between the page and session chat through the Mooi
  platform agent API, so agents can read statistics and retrieve the tracker snippet as well as manage
  configuration.

## Accounts and administration

- Account area: profile, linked GitHub and Google accounts, provider accounts and other personal settings;
  secure storage.
- Roles. **Admin** gets a tabbed console with rich, live insights and controls:
  - **Users**: every registered user with their last connection, who is online right now (and on how many
    devices), their live sessions and what each agent is doing, projects, provider accounts and devices,
    all updated in real time. Admins close a user's sessions, sign them out everywhere, and ban (sign out,
    close sessions, block sign-in) or unban them. Live data costs nothing while no admin watches.
  - **Agents**: minimal per-provider session defaults (adapter, model, thinking effort) preselected for
    every user; saved on change.
  - **Account session limits**: administrators configure a positive maximum of open agent sessions per
    user account (default: eight), shared across projects, providers and development, production and
    backup chats. Changes apply to new creations immediately; lowering a limit keeps existing sessions
    open. The sessions pod's capacity (all accounts together) caps the effective limit for each account:
    sized by default from the memory the pod may use (a per-session memory budget, never below eight), or
    fixed by operators; the console shows it.
  - **Settings**: administrators configure the platform-wide maximum number of simultaneous development
    previews, stored in `platform_settings` and enforced when a preview starts.
  - Other platform settings as they come.

## Other capabilities

- **Recipes**: reusable implementation recipes from GitHub marketplaces, applied from the session chat.
- **Dictation**: local push-to-talk speech-to-text in every agent chat composer.

# Guidelines

## Source of truth

- Priority: **1.** the user's new request → **2.** *Context* → **3.** current implementation.
- When a request conflicts with *Context*, follow the request and update *Context* in the same change, so it
  always states the latest vision.
- When the implementation conflicts with *Context*, align new work with *Context*, never the other way round.

## Testing

- Do not write programmatic tests: no unit, integration or end-to-end test files, test suites, test runners
  or test dependencies (pytest, vitest, `node:test`...) when adding or changing features. The repository
  keeps none.
- By default, verify without running the application: keep type checks, linters and builds passing, review
  the change for regressions and report what was checked. Type checks, linters and builds are not
  programmatic tests.
- Do not deploy the preview, start the stack, call the running services or drive the app in a browser
  (Playwright or otherwise) unless the user explicitly asks you to test the application: by default the user
  deploys and tests manually. When asked, test with those tools and report what was checked.

## Deployment channels

Three channels, each owned by one Mooi feature. Edit a channel's files only when the request comes from its
owner (its Mooi platform prompt); otherwise treat them as read-only.

| Channel | Files | Owner (only editor) | Used by |
| --- | --- | --- | --- |
| Production | `deploy/production/`, `tools/deploy-production.sh` | Mooi **production deployment** feature | Production only |
| Dev session | `compose.yml` | Mooi dev **Deploy** feature (deployment setup) | Mooi dev sessions; reused by local |
| Local | `Makefile` | Wraps the dev session channel; no logic of its own | Local runs outside Mooi |

- Never edit production or dev session files from local work, plain sessions or tools outside Mooi.
- Local deployment always goes through `make`, which only drives `compose.yml`; never run production files
  locally and never add a separate local stack.
- Files shared by channels (e.g. service `Dockerfile`s) must keep every channel working.
- Secrets live in the platform or git-ignored files (`.env`, `.env.local`), never in the repository.
- Respect isolation: keep the assigned Compose project, let Docker name resources and pick host ports, and
  manage only resources the current session owns. Agents and tools must not trigger automatic restarts or
  deploys after code changes; the Mooi dev preview's platform-managed workspace refresh is the exception
  described under *Dev deployments*.
