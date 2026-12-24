# Feature Roadmap - Skein

> Shipped work is documented in `docs/FEATURES.md`. The ideation
> transcripts behind rounds 1-3 (all shipped or deliberately skipped) and
> the 2026-07-24 backlog burn-down are archived in `docs/reviews/`.
> **This file holds only un-shipped work**: the open backlog, the
> decisions still to make, and the refusals with their re-entry triggers.

## Posture (2026-08-21): portfolio frozen, agent loop funded

The portfolio pillar (engagements, health, forecasts, intake, readouts) is
complete enough to freeze: every read surface has its write half, and what
remains below is refinement. The agent pillar - the reason Skein is not an
ordinary PM tool - has never completed one real trust loop. Until it has run
for a season with the review gate on (the default since 2026-08-21):

- No new portfolio surfaces. The portfolio items below stay listed and stay
  un-worked; refinement resumes after the season.
- Investment order: delegation contracts from the deferred specs.
- Exit trigger, cut-table style: if after one season with the gate on the
  trust rows, promotions, and delegations still read zero, that is the
  evidence to NARROW the agent surface instead - the decision is then a
  read, not a debate.
- 2026-09-28: the owner approved five features after the external-repo
  discovery (comment threads, routines, a board view, document revisions,
  GitLab forge support). All five shipped.
  The rest of the freeze stands.

# Open backlog (consolidated 2026-08-02)

This is the only home for un-shipped work. Before this date the backlog was in
four places: this file, the 2026-07-24 implementation plan (now
`docs/reviews/2026-07-24-implementation-plan.md`), and two review transcripts.
Every item below was checked against the code on 2026-08-02, and again on
2026-08-09 after the product-gap ships. The items that were already built were
dropped, not carried forward.

The ID tags are kept because source comments cite them. `TD1` and `TP5` and
their neighbours are named in `frontend/app/globals.css`, `frontend/lib/theme.ts`,
and `frontend/lib/whimsy.ts`.

## Extension surfaces to add only on demand

The first workplace extension API ships routes, jobs, policy, identity,
governed tools, specialists, events, isolated data, workflows, frontend
navigation, and manager dashboard cards. These additions remain deferred until
a real extension needs them:

- Frontend detail panels, forms, general actions, notification renderers,
  theme packages, and terminology packages. A theme package is a theme code
  (the JSON `applyThemeCode` accepts: pack, colorway or two hues, appearance),
  never CSS or script - the hue-only custom mode is what keeps every shared
  theme inside the contrast gate, and a new pack stays in the repo where
  `scripts/check_theme_contrast.py` covers it.
- Durable pause and resume for long-running workflow approvals (the strands
  SDK now ships an interrupt primitive - `strands.interrupt`, stop reason
  `interrupt` - which is the likely mechanism)
- Public commands for core entities other than task, blocker, and promise
  work (0.2.2 shipped those three)
- A supported alternative core database adapter
- Remote or untrusted extension execution
- A startup and shutdown lifecycle hook (removed pre-release: no consumer,
  and unlike routes, jobs, events, and migrations it ran trusted code with
  no declared identity, policy action, or timeout)
- Module dependency ordering (`SkeinModule.requires`, removed pre-release:
  composition order is core first, then the allowlist order)
- Durable per-subscriber event targets. Delivery now survives a composition
  with ZERO subscribers (2026-08-13), but an event whose type matches one
  composed extension and not a second, disabled one is still finalized
  without the disabled subscriber. Durable targets snapshot the intended
  subscribers at emission; they also carry per-target leases and an operator
  redrive.
- A field-guide contribution slot, so a private extension's user-visible
  navigation and cards can ship a discovery card the way every core
  feature must (`backend/fieldguide/knots.yaml`). Version 1 has no such
  slot, and a core knot for a surface only composed deployments have would
  be wrong in the default app.

Do not add these as empty slots. Add one narrow contract with one core use and
one private-package use when the requirement appears.

## Core convergence, deferred from the 0.2.2 release

Stock-tool convergence was planned for 0.2.2 and deferred. It needs a separate
release but adds no capability that a workplace lacks today.

- **Stock tools on the `ToolContribution` harness.** Core tools bypass it, so
  they carry no pydantic schemas, no per-tool timeout, and a different
  review-proposal shape, which leaves two review disciplines to keep aligned.
  Migrate the four `SPECIALIZED_WRITE_TOOLS` first: they already run through
  `GovernedCoreTool` with review proposals. Pending old-shape reviews must
  stay approvable, so read both shapes at verdict time the way migration
  017's contract-version field already does, and seed that test from a
  running older instance rather than a hand-written row. Model-facing tool
  names must not change: persona allowlists and session history reference
  them. Do it a tranche at a time, whenever a stock tool is next touched for
  another reason.

## Bounded-input census (from the 2026-08-03 holistic review)

The rate-cap ratchet and the unbounded list reads shipped 2026-08-09
(`tests/test_bounded_routes.py`). Task proposals now share service validation for fixed fields, but the broader census remains open.
What is left:

- **Uncapped-on-both-sides fields.** The parity test compares a PATCH to its
  create model, so a field left uncapped on BOTH passes. Four were found and
  capped; a census would prove there are no more. This is the one bound of
  the four that still has no structural test.
- **The service layer is uncapped where the route is capped, for five more
  entities.** `work.py` (task and milestone title/description) and
  `intake.py` (request detail) took their bounds 2026-08-09, and
  `review.propose_change` refuses a proposal those two would reject at apply
  time. The same asymmetry is still live for **blockers, questions,
  decisions, notes and promises**: `raise_blocker` bounds nothing while
  `BlockerEditIn.detail` caps at 4000, so `PATCH /api/blockers/{id}` refuses
  to edit a blocker quick capture itself filed. Bound them in the service and
  add them to `review.unappliable`, which is keyed by entity and today knows
  three.
- **Four routes the ratchet exempts as UNCAPPED, with their cost named.**
  They are listed in `test_bounded_routes.py::EXEMPT` so nothing new can join
  them silently, and each wants a cap or a written reason it does not need
  one: `POST /api/findings/run` (a full rule-engine sweep on demand),
  `POST /api/context-pack/publish` (rebuilds and versions a pack),
  `POST /api/playbooks/instantiate` (writes an engagement, milestones and
  tasks), `POST /api/intake/{request_id}/what-if` (a projection, no write).

## Self-serve UX (from the 2026-07-24 fresh-user review)

- **The weekly check-in tally never fills** [S, decision first] - months of
  simulated use left it at "No votes yet", and real months would too: the
  👍/👎 pair lives on My Day where nothing prompts it at a moment that
  matters. Decide the prompt (the Friday close-out ritual is the natural
  one - the week is over and the digest already reaches everyone) before
  building anything, or retire the card with the season.

One item of that review's self-serve list is open:

- [S] `?` tooltips: ISO week format on the commitment card, season definition
  on the pulse banner.

## Manager and workflow (from the 2026-07-25 ideation run)

Playbooks learn from ONE engagement: the plan is snapshot at kickoff, the
close diffs planned against actual, and an approved lesson reaches the
next kickoff of that class. Three pieces stayed behind, and the first is
what makes the other two worth anything:

- **Playbook variance across engagements** [S] - the same milestone
  slipping in three incidents running is a fact about the TEMPLATE, not
  about any of the three, and nothing totals it. One close teaches
  almost nothing; the third one is the argument. `close_out_diff` is the
  seam and `lessons.project_class` already groups them.
- **The kickoff half of the loop has no reader** [S] -
  `playbooks._instantiate` attaches past-class lessons as a note under
  `kickoff-lessons-<engagement>`, and nothing points at it: `/plan`
  reports counts only, `instantiate` does not return it, and playbooks
  have no UI. The lesson arrives and no one is standing there.
- **Nothing tracks whether an approved lesson reached the YAML** [S] -
  the drafted recommendation names `playbooks/<slug>.yaml` and a human
  edits it by hand, which is right, because playbooks are code. But the
  review's own measure for R6 was "lessons per close AND playbook YAML
  edits per quarter", and the second half is unmeasurable in-product. A
  findings rule over approved close-out lessons per class, against the
  playbook file's mtime, is the smallest honest answer.

Also, and smaller: a close-out proposal files under
`proposed_by="system"` with `origin="agent"`. It is deterministic SQL
arithmetic, which is neither of the two things the origin chip teaches a
reviewer to read (`docs/FEATURES.md`), and `_trust_by_pair`'s `is_agent`
filter drops it - so the R3 record chip renders nothing beside an
agent-labelled row. Either the glossary grows a third shape or the draft
stops claiming to be an agent.

- **C5 decision links and cascade** - a `decision_links` table, populated at
  record time and by scanning references. Consumed by scoped context packs,
  supersede notifications, and handoffs.
- **P3 shared 1:1 loop** - a pairwise-visible agenda scope and a `1:1:` capture
  prefix. Deferred until reports ask for it. The visibility tier it waited on
  has shipped (`docs/VISIBILITY.md`: `private` / `crew` / `workspace` plus
  crew membership), but a pairwise scope is a fourth case that design does
  not cover, so it still gets designed at the time.

## Agent layer (2026-07-25)

- **A4 agent-to-agent handoff** - a `handoff_task` tool that keeps the sponsor
  immutable. The hop is itself a proposal the sponsor approves.
- **A5 proposal bundles** - `bundle_id` and `seq` on `pending_changes`, with
  symbolic references (`$1.id`) resolved at apply time, per-bundle approval
  with a per-step untick, and an atomic apply. **Still deferred, and the
  trigger is now precise:** the unattended runner shipped 2026-08-08 and is
  OFF by default, so no deployment has yet produced a week of unattended
  proposals. Build this when one has, and shape the bundle around what that
  week actually filed. Its first named consumer stays the flock synthesis
  step, which is built with no tools and therefore cannot propose anything.
- Rejected proposals nag agent inboxes forever. Superseded completion rework
  now drops out - a rejected `task_completion` disappears once a later one for
  the same task is approved - so what remains is every other entity, and every
  rejection nobody re-submits. An `acked_at` column ends those.
- **Retire `SKEIN_EXTRA_TOOLS` and the `strands-agents-tools` dependency.**
  Upstream deprecated every tool Skein allows (`calculator`, `current_time`,
  `batch`, `sleep`) and plans to archive the package. Calls log a
  deprecation warning since 0.8.6, and 0.9.0 makes it an error log. The
  feature is off by default, and `backend/app/agents/extra_tools.py` is the
  only importer. Upstream's replacements, checked against Skein:
  `current_time` is covered by the system prompt's team date; `batch` adds
  nothing, because the SDK runs tool calls concurrently by default; the
  `SKEIN_MODELS` reasoning levels replace `think`; `sleep` has no Skein use
  case (`rss` left the allowlist). `calculator`'s
  suggested replacement is the vended `shell`, which Skein refuses. Build a
  small Skein-owned arithmetic tool only if a deployment needs exact math.
  Removing the package also drops its dependency tree from the image
  (`slack-bolt`, `botocore`, `rich`, `prompt-toolkit`, `dill`). The
  release note must tell operators that the variable is ignored.
- **A failed or unknown MCP review row has no error code.** The ledger row
  says `remote_error` or `deadline_exceeded`, but
  `extension_review_invocations.error_code` stays empty for `mcp_tool`,
  because `mcp_tools._refusal` carries no code and `execute_reviewed_mcp`
  returns none. Carry the audit code through the refusal.
- Notify-tier writes link to an empty `/review`.
- The review registry has no registration-time assertion on apply-handler
  signatures - a mismatched handler surfaces at apply time as a caught
  runtime error, not at startup. Assert the signatures when the registry is
  built, or record the runtime guard as the accepted answer.

## Developer loop (2026-07-25)

- **Test turns that match production.** `conftest._turn` leaves the agent
  identity as "agent", not the persona, and does not apply the shared-chat
  tool allowlist (`SHARED_CHAT_TOOLS`), so a test can call a tool the worker
  never offers. Make it match `team_agent` and the shared-chat worker.
- **F6** CLI argument grammar normalization. The commands that take an
  action word still validate their own combinations by hand in `main()`.
- Use HTTPS for the browser stage in
  `examples/workplace-extension/scripts/local-contract.sh`. Playwright's API
  client omits Secure cookies on HTTP loopback. Reuse the TLS approach in
  `scripts/reference-frontend-contract.sh`.

## Ops (from the 2026-07-24 architecture review)

- **Runner isolation** - move CI to an ephemeral sandboxed host before ever
  re-adding a pull_request trigger; consider rootless docker for the runner.
  Ops work on the runner host, not a repo change. (The proxy-aware client
  addresses item that lived beside this one shipped: `SKEIN_TRUST_PROXY_HOPS`.)
- **An automatic dump before the migrations** [M, owner decision] - the start
  applies pending migrations before it checks the daily backup, so the backup
  before an upgrade is a manual step (`deploy/k8s/OPERATOR.md`, step 5).
  Decide first if a failed dump stops the boot or only logs an error. Two facts
  for the build: `admin.backup()` writes activity and digest rows, so it cannot
  run unchanged on an older schema, and retention keeps 14 dumps by count, so a
  pod that restarts again and again must not write one dump for each restart.
- **The Postgres service image and Docker Hub's anonymous pull limit** [S,
  owner decision] - every database job pulls `postgres:17-alpine` from Docker
  Hub unauthenticated, three jobs per run, and GitHub's shared runner IPs
  exhaust the 100-pulls-per-six-hours limit on a busy evening (2026-10-09:
  the 0.6.16 release run failed twice in "Initialize containers" with
  `toomanyrequests` while three Dependabot runs pulled beside it). A rerun
  cannot rescue a release run: `validate_release_run.py` refuses a run with
  more than one `packages` attempt, so every failure costs a new commit.
  Three ways out: Docker Hub credentials on the service containers
  (`credentials:` in both ci.yml copies, two repository secrets; smallest,
  needs an account); the ECR Public mirror
  (`public.ecr.aws/docker/library/postgres`) with a new digest, since its
  image index differs from Docker Hub's and the pin sits in eleven files
  under the release contract; or PostgreSQL 17 from the PGDG apt repository
  in a step, as the "PostgreSQL 17 client" step already does, which removes
  Docker from CI (largest, and the Gitea runner image must allow apt).

## Work durability and multi-replica validation

Intent: [Work durability, at one replica or several](intent/work-durability.md).
Keep one backend replica with Recreate as the default. PostgreSQL and shared
ReadWriteMany storage are the infrastructure choices. Do not add a browser
write queue or automatically replay an external action with an unknown
outcome. Local test success does not authorize a production replica increase.

The first deployment targets an environment that cannot reach GitHub.
A Teams integration is deferred until the team identifies a concrete
workflow need. It is not a launch prerequisite.

- **OpenShift multi-replica rollout gate.** After the container drills pass,
  validate the actual ReadWriteMany storage class, shared data and backup-mirror
  mounts, permissions, file durability, Route behavior, and pod placement on
  separate nodes. Exercise pod loss, termination grace periods, readiness and
  draining, and old/new image overlap with compatible migrations. Prove restore
  and reconciliation with the deployment database role and persistent volumes.
  Only then add an opt-in multi-replica overlay with RollingUpdate and a
  PodDisruptionBudget, together with updated deployment contracts and operator
  instructions. Preserve the single-replica default. Extra backend replicas do
  not provide database or storage high availability.

## Delight (2026-07-25)

- **W1 the Skein takes flight** - one goose per ship this season forms a V on
  Team Pulse. A flock of geese in flight is called a skein. Count-based,
  team-level, and it resets each season.
- **W2 onboarding goose takeoff** - the completion moment is a silent no-op
  today. Show the card once more with the goose lifting off.
- **W3 dye-lot season names** - deterministic natural-dye names per season
  index, and a season-close ritual line.
- **W4 `honk`** - a ⌘K easter egg. One goose glides across the viewport,
  nothing is persisted, and reduced-motion is respected.
- **W5 the Bolt** - the selvage permanently gains one repeat per ship. (A
  transient 700ms celebration shipped; the permanent repeat did not.)
- **W6 epitaph pool** for blocker funerals, seeded by blocker id.
- **W7 loose threads** - woven 404 and error pages. There is no
  `not-found.tsx` at all today.

## Decisions needed, not builds (2026-07-25)

These are not features. Each one needs a decision. The three that are
settled (time zone, the auth bridge, `wip_by_person` egress) were dropped
2026-08-09 - `docs/FEATURES.md` records what shipped. What survives of them:

- **Time-zone deploy note, not a build:** daily and weekly job claim keys
  (`db.claim_job`) changed from the UTC day to the team day, and old keys are
  never reconciled. Deploying between 20:00 and 24:00 local can therefore
  skip exactly one run of a daily job whose next-day key was already claimed
  by that evening's UTC-keyed run. Deploy outside that window, or accept one
  missed digest.
- **Auth follow-on, not blocking:** refresh-token rotation if the
  deployment's IdP issues rotating tokens.
- **`promised:` audience is ambiguous at capture time.**
- **If HMAC is ever added to the activity chain** - changing the preimage
  invalidates every existing chain AND contradicts the append-only anchor
  log. Plan it as a logged genesis reset, never a migration.
- **`statement_timeout` is not classified as load.** A cancelled query
  (SQLSTATE 57014, `psycopg.errors.QueryCanceled`) answers 500, and a retry
  with nothing changed succeeds. Chat search sets a local 3-second timeout
  and handles its own cancel (`services/chat_threads.py`). Nothing sets one
  globally, so only an operator's setting or a cancelled backend reaches
  the 500. If one is ever configured, map it to 503 with Retry-After
  (`db.BUSY_ERRORS`), and decide how a query that always times out stays
  visible as a fault.
- **May an agent create records in a crew for a crew member?** An agent is
  in no crew, so `crews.assert_writable` refuses it, and the gate refuses
  such a create up front (`_gate._creates_in_a_crew`). Allowing it means the
  gate, the approval re-check (`review._revalidate_policy`, which resolves as
  the agent) and the apply all resolve crew membership as the requester, and
  a crew row gets an agent author that no member added. Decide before
  building.

## Insights & usage (from the 2026-08-02 buzz review)

- **Per-rule `enabled` flag for findings** - silence a noisy rule by config
  rather than a deploy. (The usage-UI item that lived beside this one
  shipped: the AI usage and estimated cost card on Work → Health.)
- **job_stale rows dominate the findings feed** [S, decision first] - five
  stale jobs render five high-severity rows at the top of /insights and push
  team findings below the fold, while `digest_findings` already collapses
  job_stale to one line for the digest. The tension is real on both sides:
  /insights says it measures the system, so per-job detail is its job - but
  five red rows are one condition (the scheduler is not running). Decide
  whether the feed folds them like the digest or the OperationsCard link
  absorbs the detail, then build the one chosen.

## Theme system (from the 2026-07-27 review)

TD1, TD2, TD6, TP5, TP6 and TP3 shipped. Open by choice:

- **TD3** density dial through `--spacing` (ledger dense, atelier airy).
  **TD4** loom weft, real cloth with warp and weft. **TD5** phosphor dark-mode
  bloom and heading glow.
- **TD7** ledger masthead rule with 20px text-aligned ruling. **TD8** atelier
  laid-paper texture, light mode only. **TD9** high-contrast plain heading face
  with a 3px focus ring. **TD10** phosphor light mode as paper teletype.
- **Vellum pack concept** (drafting grid, blueprint night). Run
  `scripts/check_theme_contrast.py` before shipping it.
- **TP1 named presets.** Revisit only if the custom editor grows.
- TP2 per-appearance packs, TP4 seasonal, TP7 OS accent and TP8 scheduled dark
  are all skipped. TP7 is not buildable.

## From the PM Review (2026-08-03)

K1 (forge webhook), K2 (short-id fast path) and K3 (@mentions) shipped
2026-08-03. The open question K1 carried is answered: the webhook
signature is a door, so `verify_forge_signature` lives in
`routes/deps.py` beside the others. Still deferred, and still for the
stated reason: outbound sync and echo suppression (Skein writes nothing
back, so there is no echo), and comment import (`origin` has no
external-author value - that provenance decision must be made
deliberately, not implied by an importer). Issue events move nothing: a
forge issue is a second place to track the work, which is the thing
Skein exists to stop. (K4, the `?task=` side peek this section carried,
shipped 2026-08-08.)

## From the product-gap review (2026-08-08)

Three commissioned perspectives - manager, IC, and the agent layer as a
multi-agent system - reviewed the shipped product against this backlog.
Transcripts and rankings: `docs/reviews/2026-08-08-product-gaps.md`,
which is also the definition site for G1-G10. The shared diagnosis: the
backend ran ahead of its surfaces - search, usage, the worklog, and
forecast calibration were computed and never delivered to where a
person looks.

Still open from that review:

- **G6's evidence pack** - trigger unchanged: worth building when a
  real promotion decision is near, and that needs verdict volume the
  runner has not produced yet (`SKEIN_AGENT_RUNNER` is empty by
  default, so only a delegation starts an unattended turn). A promotion
  decision needs what was approved, not how many times. [M]

The suggested order this section carried (manager frame, then CLI,
then census) was revised by the 2026-08-09 product-strategy review -
the current order lives in that section below.

## From the product-strategy review (2026-08-09)

A three-lens review - developer, manager, and the product as a
human-and-AI operating system - of everything shipped. Transcript:
`docs/reviews/2026-08-09-product-review.md`, the definition site for
R1-R7. The diagnosis repeats 2026-08-08 in a smaller radius, plus one
new theme: computed value still fails to reach a reader in places, and
several loops stop at 80% - the trust flywheel has no flow, playbooks
never learn from their own engagements, and waiting-on edges give the
person typing them nothing back.

- **R8 runner wake reads: attention** [S] - `get_attention` is in the wake
  tools, and on an unattended turn it answers that the turn has no requester
  (`tools/portfolio.py`), because it resolves the REQUESTER from the turn's
  own viewer. A real answer needs a requester context on the runner first.
- **The per-task unblock count on My Day** [S] - the task peek and the
  cockpit card both show what finishing a task releases; My Day does not,
  so the number is absent from the one surface people open first. The
  `blockers.task_id` half of the original spec stays dropped on purpose -
  `services/work.py::_blocked_by` records why a blocker edge is not
  released work. My Day now leads with the week's commitment and marks it,
  which is the other half of the same complaint.

**Dogfooding.** Not a build, and blocking two triggers: put flow through
the trust loop in our own deployment - `SKEIN_AGENT_REVIEW=1`, real delegations
with real sponsors, one agent named in `SKEIN_AGENT_RUNNER`. A5 and
G6 both wait, by their own stated triggers, on the verdict volume this
produces.

That note is the binding item now. The proposer's record renders from
real verdicts, and in trusted-header mode no verdict counts
at all, so the surface is currently proving itself against an empty
table.

## Left by the pre-merge review (2026-08-09)

Named here because the rest of that review shipped and these did not.

- **The focus ring is marginal in dark mode** [XS] - `--thread-solid`
  against `--surface-raised` measures 2.90 to 2.99 on loom, ledger,
  hermes and phosphor, under the 3:1 floor for a non-text indicator.
  Against the page background it passes everywhere, so only the inner
  edge is short. `scripts/check_theme_contrast.py` sweeps that token
  under white text, not this pairing.
- **`PARTY_CAP` caps parties, not items** [XS] - one party carrying 600
  open threads still reaches the page height the cap was added to fix.

## From the live product study (2026-08-15)

Drained from the study transcripts in `docs/reviews/2026-08-15-product-study-*`
when they closed. Everything else in those files either shipped on
`proposed-features` or was refused there with a reason.

**Reachability - a bounded read with no route to the rest.** Each of these
stores rows that no surface can reach. They share a shape and are worth
sizing together, but they are not one build: the study refused a global
history center, so each surface keeps its own bound.

- **Unread notifications past the first 20** [S] - `services/briefing.py`
  reads `ORDER BY id DESC LIMIT 20` and My Day renders at most five groups.
  Retention prunes only READ rows older than 90 days, so an unread row past
  the window is stored with no count and no route to it. Advances when a live
  reader exceeds 20 unread rows.
- **The Insights findings feed** [S] - `services/insights.py` calls
  `list_findings(weeks=4, limit=50)` with no cursor. (The duplicate half
  shipped: a persisting condition now collapses to one row per (rule,
  subject) with a since-week, so the bound is spent on distinct conditions.)
- **The agent inbox rejection window** [S] - ten rows, and the superseded
  `task_completion` anti-join that shipped clears only one cause. See the
  `acked_at` item under "Agent layer" for the rest.
- **Divergent bounds across surfaces** [M, decision first] - reports, chats,
  findings, notifications, decisions, requests and agent notes each have a
  different reachability limit. Define a shared rule for the remaining surfaces.
  Reports, solo-chat history and notes (`GET /api/notes?before=`) now have cursors, but the broader bounds decision remains open.

**Named, blocked on a decision rather than on effort.**

- **Legacy and aggregate review-notification repair** [M] - migration 002
  types new proposal notifications, so pre-002 rows still sit beside their
  proposals untyped. Separately, a batch ingest summary keeps claiming
  "1 proposal awaiting review" after that proposal is rejected. Needs a typed
  batch identity and an idempotent repair, not a second filter.
- **The rest of the verified-trust contract** [S] - the shipped half stopped
  inferring a last verdict from a zero streak. Reviewer name, verdict time and
  identity strength on rejected inbox rows did not ship.

**Daily-surface ergonomics, each with study evidence.**

- **My Day active-task window** [S] - capped at 200 active tasks with no
  overflow count, and the sort carries no final task-id key, so equal-ranked
  rows order unstably between reads. The instability is the smaller half and
  the cheaper fix.
- **Task-panel editing, the second half** [S] - the panel edits status,
  priority, assignee, due date and `waiting_on`. Description, commitment
  week and visibility still have no path there, and visibility needs a
  transition rule before it gets one. The one-way widening shipped
  (`services/sharing.py`, "share with the team"); narrowing is still open.
- **Browse task pagination** [M] - each loaded task list still renders at
  once, with no cursor to reach rows beyond its bound.
  The local filter and compact task projection shipped, but neither adds pagination.

## Cut, with re-entry triggers

Deliberate refusals, from the 2026-07-24 synthesis and the 2026-08-02 buzz
review. Each names the condition that reopens it.

| Cut | Trigger to revisit |
|---|---|
| Shadow authority level | Proposal volume overwhelms the review queue. The review queue *is* shadow mode today. |
| `entity_links` table, registry, thread view | A 4th typed relationship with a named consumer. |
| Attention budget, ack states, dedupe keys | Proposal rows now suppress notifications through a typed relation. Revisit the broader system when another repeated-notification class has measured cost. |
| Trust profile partitions by model version | A model swap causes a problem that review stats did not catch. |
| Auto-quiet findings rules | The rule count or the noise grows beyond hand-tending. The maintainer retires rules at season end today. |
| Stakeholder signed status pages | Real stakeholder demand AND real auth. Then build it as a push-generated static artifact, never by exposing the app. |
| Crew context-pack surfaces (UI mention, CLI flag, scheduled publish) | A crew actually asks for a pack scoped tighter than the workspace. The API works today (`?crew=`, membership-gated); only the surfaces were cut. |
| Coordination-debt and closed-loop-rate metrics registry | Multi-team scale. |
| Playbooks 2.0, delegation contracts (full entity), evidence pack, transactional outbox, capability broker | Deferred. Specs are in `docs/reviews/2026-07-24-agent-sol.md`. The contract's acceptance-criteria and check-in slice shipped 2026-08-21; the remaining fields (per-delegation budget, authority scope, escalation conditions) wait on a season of the shipped pair being used. |
| Employee private-prep sections | Refused until the journal separate-store pattern is proven. |
| Post-compaction context re-injection | A real long-chat complaint - `summarize` plus the scoped context pack cover it today. If built: use the SDK's `strands.vended_plugins.context_injector.ContextInjector`, which adds text to the latest user message for one model call and never writes it to history or the session, so no trim/re-inject loop can form. It also replaces `SKEIN_CONTEXT_PIN_FIRST`, which is inert across turns (FEATURES, Long-chat memory). Keep memories in the system prompt: moved into the user role, they change authority. |
| Honest tombstones for deleted tasks/chats | A deletion dispute the hash-chained ledger and the loud feed row do not settle - today they meet the need more strongly than a tombstone would. Private 1:1 notes and decision supersession keep their existing tombstones. |
| Presence as a lease, not a flag | Only if a boolean live-dot is ever added. `last seen` timestamps are honest forever; a lease fixes a live-dot outliving a dead process, and no such dot exists. |
| Requirement/Outcome record layer (2026-08-21 control-plane thesis) | A real engagement retro produces a traceability dispute - "which requirement did this work serve" - that `engagements.outcome`, milestones and decisions could not settle. A new entity costs seven gated registries; the dispute is the evidence it repays that. |
| Assumption records (statement, owner, verification plan, expiry) | An engagement fails on an assumption nobody wrote down, and the retro shows `kill_criteria` plus a dated decision could not have held it. |
| Acceptance checks + validation evidence as records | The evidence-gap findings rule (Insights backlog) fires often enough that teams act on it. The rule is the cheap probe; the records are the expensive answer. The display half shipped 2026-08-22: rows an `acceptance_criteria` names now resolve to their current status on the approval card. |
| Recurring calendar events (RRULE) | A team creates the same weekly meeting by hand more than once a month. A playbook ritual creates one event per listed entry, not a series. |
| Calendar week view with hour rows, drag to reschedule | The month grid is in use and someone asks to see one day's times side by side. |
| Two-way Outlook, Exchange or Teams calendar sync, and ICS import | An explicit deployment requirement (runtime isolation, AGENTS.md), or a team that types the same meetings in twice. The ICS feed stays the one export. |
| Per-person ICS feed with private events | A request for it, and a per-person feed token designed first: the feed token is shared today. |
| Reminders before a meeting | People stop using the ICS feed in their own calendar client. |
| Lessons, milestones or memories linked to a meeting | A retro or review workflow that asks for it. Milestones already show on the calendar by their due dates. |
| An agent tool that links an existing record to a meeting | A design that keeps the record's id out of the proposal. The review queue shows a proposal to every reader of its target, the meeting, so a private record's id reached them. Agents link at creation through the create tools' `event_id`. |
| An event picker in the capture palette (`C`) | Linking after the fact from the meeting panel is common enough that the extra step costs time. |
| Board swimlanes | A planning question that capacity and `/planning` cannot answer. Then lanes over the open columns only, with no per-person counts: a lane beside Done is a leaderboard (docs/INSIGHTS.md). |
| Board polling or a push channel | A 409 on a shared standup board is reported. The board reloads on events, on focus and after its own writes today. |
| A service rule that refuses leaving Blocked with a blocker open | A task reaches Done while a blocker raised before it finished is still open. A blocker raised on a task that is already done does not count: a stale board or panel files one on purpose. The board asks the reader to resolve first, and an API client, the `update_task` tool and the forge webhook can still move a blocked task. |
| Board hotkeys | Someone asks for them after a season of use. The Move button and the panel reach every move by keyboard. |
| A "this week" board lens | Someone asks to see only the committed week on the board. Plan the week shows it today. |
| Manual card order on the board | Two tasks of one priority need an order that priority and id cannot give. A rank is a migration and a write per drop. |
| WIP limits per column | A team asks for a limit on In progress after a season of use. |
| A CLI or MCP board | Someone asks for a terminal board. |
| A comment count on each board card | A person asks for it. The task panel shows the thread. |
| User-defined board columns | A team needs a state that the five task statuses cannot hold. A column is a status, and a new status changes every flow metric. |
| Card editing on the board | People report that they open the task panel many times a day to change one field. |
| Monthly routines | A person asks for a month-end routine. Add `every_months`, and the tick does not change. |
| Routine assignee rotation | Someone edits a rota routine by hand more than twice a month. |
| "Run now" for a routine | People delegate a copy by hand to test a routine. |
| An agent write path for routines (a routine proposal, chat "repeat this") | A person asks the Chief of Staff for recurring work and it cannot help. It needs a new gated entity in all seven registries. |
| A read tool, MCP tool or CLI command for routines | A second surface asks what repeats. |
| Take over a departed owner's routine | A paused shared routine is recreated by hand after an offboarding. |
| Wider `WAKE_TOOLS` for routine turns (`supersede_decision`, intake scoring) | Sponsors copy sweep drafts into records by hand for a month. |
| Future routine firings on the calendar | Someone asks the calendar when a routine runs next. |
| Routine recipes: `backend/routines/*.yaml`, a `SKEIN_ROUTINES_DIR` overlay, a validator in `scripts/lint.sh`, "Start from a recipe" filling the form with a copy | A second person writes an agent routine by hand. |
| Playbook routines: `routines:` beside `rituals:` in `backend/playbooks/*.yaml`, a `routines.engagement_id`, created paused with a reason, paused when the engagement closes, each firing through the policy engine | Two engagements of one class repeat the same weekly task. |
| Sharing an event to a wider tier | A request for it. It goes in `sharing.py`, which only widens, so no linked row becomes wider than its meeting. |
| Authority matrix split by action class (internal edit vs external send) | An agent holds `autonomous` on an entity where one verb is internal and another leaves Skein (mail, webhook, customer surface). Today no tool on a granted entity crosses that line - the split waits for the tool that does. |
| Document live co-editing, presence, locks | A 409 lands on the same document more than once a week. |
| Merge help after a document 409 (base → head beside the unsaved text) | People report retyping after a 409. |
| An agent restore tool for documents | A reviewer asks an agent to "undo that edit". |
| MCP and CLI document commands | Someone edits a design doc from their editor. |
| An @mention scan on a document save | A person asks to be pinged from a document. |
| `document` as a `refs.TARGETS` word | An agenda or a thread names a document and it renders as plain text. |
| Rename and delete a shared document | The first request. |
| A document revision cap or pruning | A document passes 200 revisions, or `document_revisions` passes 5% of the dump. |
| Share a document to a wider tier (`sharing.SHAREABLE`) | Someone copies a private draft into a new workspace document to share it. The mutating document routes then take `policy_context.hold_resource` first. |
| A person's document filed under an engagement | A person asks to see their document on an engagement page. It needs `scope.assert_relationship_contains`. |
| An agent reads a person's private document in that person's own turn | A request for it. `read_artifact` reads the workspace tier. |
| `engagements.repositories`, a server-side repository-to-engagement link | A server-side reader needs the link, for example a CI blocker filed against its engagement. The id lives in the `AGENTS.md` marker today. |
| MCP `get_context_pack(repo=)` | An MCP client works outside the repository, where the marker is not readable. |
| Per-project GitLab tokens in a sealed store | A repository's maintainers must not hold the token that moves every other repository's tasks. |
| Two GitLab tokens during rotation | A rotation loses deliveries. |
| Crew-tier CI blockers | A crew repository's name must stay in the crew. The GitLab pipeline blocker is workspace tier. |
| Automatic context pack refresh in repositories | Reports of a stale pack. |
| Outbound GitLab calls (merge request comments, commit statuses, an API token) | An open decision for the owner (AGENTS.md, "Runtime isolation"). Nothing is written back today. |
| Nested replies in a comment thread | One thread carries two interleaved conversations. |
| Comment edit history | Somebody needs a comment's text from before an edit. |
| Comment search | Somebody searches for a thing said in a thread. |
| Mute a thread | Somebody asks to stop thread notices. |
| Comment extension events | A workplace module asks for them. |
| `skein comment` in the CLI, and MCP `read_comments` and `post_comment` | A terminal user without MCP asks, or an MCP-connected agent holds a delegation and its sponsor asks for the reply in the thread (about 20 lines, `docs/intent/task-threads.md` open question 1). |
| Comment pagination past 200 | A thread reaches 200 comments. |
| Reactions on comments | Refused: no workflow asks for them. |
| Indexed chat search (`pg_trgm` with a `gin_trgm_ops` index on `chat_messages.content`) | Chat search gets slow for a heavy user (40 to 270 ms for 12,000 messages today), or its 3-second statement timeout stops ordinary searches. The database owner installs the extension first: the app role cannot (`deploy/postgres-init/10-app-role.sh`). |
| Exact phrases and word forms in chat search (`deploying` finds `deployed`) | Somebody asks. Part-of-a-word matching covers most of it: `deploy` finds both. |
| Chat results in the nav search box | Somebody looks for a chat from the nav box. Chat text stays out of `search_index` whatever the answer. |
| More than 30 chat search results, or every matching message in one chat | Somebody needs a match the 30 hide. |
| Date and author filters in chat search | Somebody asks. |
| Agent tool, MCP and CLI access to chat history | Refused for now. An agent tool sends old chat text to the model provider, and MCP or the CLI sends it to an outside client. Each needs its own privacy decision. |
| Semantic search over chats | Refused. Chat text must not reach the embeddings endpoint (`search._embeddable`). |
| Captured GitLab webhook fixtures (`backend/tests/gitlab_payloads.py` is built from GitLab's documented shapes) | The first webhook on the internal instance. Capture push, branch deletion, merge request open, close, reopen and merge, one failed and one passed default-branch pipeline, a merge request pipeline, a child pipeline and one stopped at a manual gate from Recent events, and record the GitLab version. Check the facts `docs/intent/gitlab-forge.md` D14 lists. |

## Deferred by the agent-discovery adoption (2026-08-30)

The adoption program refused each of these on purpose. The trigger column
is the evidence that funds the build - none of them is worth building early.

| Deferred item | Trigger |
|---|---|
| Context offloader on wake and allowlist paths | The storage backstop logs every tool result it truncates ("the context offloader did not ride this path", `agents/session_store.py`). A season of that line accumulating is the evidence. The build carries a documented exception to the WAKE_TOOLS contract, because the plugin registers its retrieval tool outside `build_agent`'s filtering. |
| Plaintext-tool-call detection in the turn guard | A keyless operator reports empty turns on a local or `openai_compatible` model - those models can emit tool calls as TEXT, and the turn guard's "Nothing was filed" receipt cannot name the cause. Detect via the known marker grammar and attribute it. Never repair or execute the parsed call: it skipped the model's own tool interface and every gate assumption downstream. |
| Token-budgeted context pack (`?budget=`) | An operator tunes `SKEIN_AGENT_RUN_TOKENS` - a per-run token ceiling is honest only when the wake prompt has a known size. Deterministic whole-section truncation in a declared priority order, reporting what was dropped. The refused version stays refused: no LLM summarizer inside the pack builder (keyless path). |
| Watch subscriptions on tasks | People ask to follow work they neither own nor are named in, more than once. Self-visible ONLY - no watcher list, no "N people watching" - or it fails the anti-surveillance rule. If built, take openclaw's standing-intents shape (`docs/concepts/standing-intents.md`): a keyword match with no model call, at most 3 fires, 24 hours between fires, a 90-day expiry, and it matches only rows the person can already read. Comment threads cover following a task you commented on. |
| Offload thresholds as admin tunables | An operator has a standing reason to change `SKEIN_OFFLOAD_RESULT_TOKENS` / `_PREVIEW_TOKENS` between deploys (the settings rule's question 4). Until then they stay env-only. |
| `wording.py` STE ring promoted to fatal | The warn count in `scripts/check_ste.py` stays at zero across a few releases (currently zero). Same staging the knots gate went through: warn until clean stays clean, then gate. |
| Live consult-quality eval | A deployment with a few weeks of real consults. The routing eval scores DESCRIPTIONS (TF-IDF), and the 2026-08-30 merge already showed the proxy's failure mode: a description tuned to the fixtures. Tier 1 is deterministic assertions over live traces - consult fired, right slug, count within the turn budget, writes landed as proposals - with cases accruing from the feedback corpus (`kind=finding`), not cold authoring. An LLM judge is NOT the gate: it would add cost, nondeterminism, and a second Goodhart surface to cover only the fuzzy remainder ("framed, not repeated"). At most it becomes an ad-hoc triage labeler once the corpus outgrows human reading. |

## Remote MCP servers (2026-09-01)

The personal tier shipped 2026-09-01 (`services/mcp_servers.py`, Settings →
Connections). The tiers differ in trust, not only in scope: the system tier
is operator-classified, the personal tier is annotation-classified with every
write under review. What is left:

- **Team tier** - an administrator or crew steward registers a server with
  `scope = 'team'` in the same `mcp_servers` table, scoped to one crew or to
  everyone. The credential is a Secret key name (`auth_token_env`) or a
  sealed token. Metadata is derived as for the personal tier, and an
  administrator can tighten a tool's effect or risk, never loosen it. The
  steward check is `crews.assert_steward` inside the write's transaction,
  the route answers strong plus named admin, and the personal-write review
  rule relaxes to the policy engine's verdict because a steward classified
  the server on purpose. Trigger: a second person asks for the same server
  a colleague already registered.
- **Standing approval for one personal write tool** - a reviewer approves
  each personal write today. Once a tool has a run of approvals, a reviewer
  can grant it a bounded standing approval (a count or a date), recorded
  as an authority row keyed on `server_id:tool:version`, and the review rule
  reads it. The version is the first-use contract digest, so a changed
  description or annotation voids the standing approval (A2A §7.6.4: an
  authorization covers only the scope it names). Trigger: the same personal
  tool reviewed and approved ten times.

## Skein as an MCP server (2026-09-02)

The HTTP endpoint with per-person identity shipped 2026-09-02
(`mcp_server.remote_app`). The architecture review that followed judged the
shape sound and left these:

- **Generate the MCP tools from the chat tool registry** - `mcp_server.py`
  is a third hand-written surface beside `routes/api.py` and `app/tools/`,
  and it drifted once already (the D4 batch). `remote_app` sets the same
  context variables the chat turn sets, so most `ALL_TOOLS` bodies would run
  unchanged behind one annotations table. The caveat that keeps this from
  being a straight swap: several chat tools take an identity argument the
  model controls (`asked_by`, `answered_by`, `about_user`) that the MCP
  twins deliberately derive from the caller, and `get_my_day`/`my_inbox`
  must keep taking no person parameter (tests/test_privacy.py). The build
  is an allowlist with per-tool argument overrides, not a blanket export.
  Trigger: the next parity gap.
- **An agent-key door on `/api/mcp-server`, then deprecate stdio** - the
  stdio process exists for a service identity with no person behind it,
  and `SKEIN_MCP_MODULES` is a second policy composition per deployment
  (the module calls it the fail-open shape). Once the HTTP endpoint accepts
  an agent-owned key and acts as that agent, stdio has no remaining job.
  Trigger: a deployment that runs the stdio process in-cluster asks for a
  second one.

## Left by the security and privacy audit (2026-09-26)

The audit's confirmed records shipped in seven commits ending 2026-09-26.
What stays open needs a deployment fact, an owner decision, or a change
larger than its finding.

- **Host allowlist for the open trusted-header door** - in trusted-header
  mode with no `SKEIN_API_TOKEN` the backend answers any `Host`, so a
  DNS-rebinding page is same-origin with an instance reached by address and
  port (compose on a VM, `skein.sh`). The OpenShift Route refuses a foreign
  Host on its own. **The trigger has fired:** `skein.sh` runs trusted-header
  on every developer laptop, and the browser-origin check adds
  `request.url.netloc` to its allowed set (`routes/auth.py`), so a rebound
  page passes it. `mcp_server.py` also sets `security_settings=None`. Shape:
  Starlette's `TrustedHostMiddleware` in trusted-header mode only, allowing
  the loopback names, the hosts in `SKEIN_CORS_ORIGINS`, and an env-only
  `SKEIN_TRUSTED_HOSTS` (question 2 of the settings rule). The refusal names
  the variable to set. Model: agentgateway `mcp/dns_rebinding.rs`.
- **The trusted-proxy hop must be forced** - `SKEIN_TRUST_PROXY_HOPS` counts
  the hops whose `X-Forwarded-For` the rate buckets read, but nothing makes
  traffic arrive through it; a direct peer picks any address's bucket.
  Trigger: a deployment that exposes the backend Service outside the Route.
- **Pin the MCP connect to the addresses the SSRF check resolved** - the
  check in `services/mcp_servers.py::check_url` resolves the host once at
  registration and the connect resolves again on its own, so a name that
  changes its answer between the two reaches loopback or link-local. The
  egress NetworkPolicy holds on the cluster; a pinned transport
  (`agents/mcp_tools.py`) would hold everywhere. Trigger: a deployment that
  registers MCP servers from names it does not control.
- **The Atlas example drain reports another engagement's retry as its own**
  - `_has_deferred_status` in the workplace example's `integration.py`
  answers for every deferred delivery, so one engagement's pending retry
  makes every caller's delivery read as unavailable. Scope it to the
  external ids the call delivered. Trigger: a workplace that adopts the
  example's status outbox.
- **Sign-out URL carrying an ID token the API accepts** - only when the ID
  token's audience includes the API audience; an identity-provider fact.
- **The embeddings notice on the MCP tools and the CLI** - the search box
  and the `/search` reply say the query leaves the deployment; the MCP
  `search_workspace` and recall tools and `skein search` carry a person's
  typed query with no notice. Trigger: embeddings enabled on a deployment
  whose people use the CLI or an MCP client.
- **First-use review for system MCP servers, per person** - a system
  server's read tools receive model-written arguments from every turn with
  no review; the Settings card now says so. Trigger: a system server that
  is not run by the same operator as Skein.
- **A human invitation always shares the whole room history** - humans get
  no `history_from` join point, agents do. Trigger: the first steward who
  asks to invite someone from now on.
- **Room read cursors are shown to every member** - a per-person setting,
  default off. Trigger: a member asks not to be seen reading.
- **Erasure leaves subject data the decision never listed** - journal notes
  other leads wrote about the person, their `private.audit` rows, the
  `api_keys` owner and label, the ended pairing, and 365 days of
  `usage_log`. Mentions and adoption counters now go. The rest is an owner
  decision: each is another author's record or an audit trail.

## Found by the review of the blocker form (2026-09-28)

- **An agent's blocker that names a task and a meeting takes the locks in
  the wrong order** - `core_tools._resource` holds the task, then
  `raise_blocker` probes the meeting (`check_event_link`), while
  `schedule.link_item` holds the meeting and then the item. Both at once can
  deadlock. `raise_blocker` itself takes the meeting first. Fix the tool
  path to hold the meeting before the task.
- **`POST /api/blockers` decides policy on an unlocked task read** -
  `blockers.create_policy_context` reads the task without a hold, so a
  relink between the decision and `raise_blocker` applies a rule chosen for
  the old project. Hold the task there with `policy_context.hold_resource`.

## Found by the pre-release review (2026-10-18)

- **The agent write gate decides policy on unlocked reads** -
  `tools/_gate.py::gated_write` resolves the task context with plain
  SELECTs (`work.task_update_policy_context`, `policy_context.for_change`),
  so a concurrent relink can move the row between the decision and the
  write. REST and MCP hold the row first (`policy_context.hold_resource`);
  chat's core write tools do not. Hold the resource row first in
  `gated_write`, before the ledger lock, and race it in a test.

- **An atomic REST route holds its row lock between two worker threads** -
  an `extensions/fastapi.py::_ATOMIC_POLICY` route runs the policy
  dependency and the handler as two thread-pool calls inside one
  `db.async_transaction()`. The dependency holds the deciding row
  (`policy_context.hold_resource`), and the connection sits idle in
  transaction until a second thread is free. When every REST thread waits
  on that row, the handler never runs, PostgreSQL sees no cycle, and every
  sync REST request in the process stalls until `lock_timeout` answers 503.
  Task creates under a milestone reach it through their foreign key check
  during a `PATCH /api/milestones`: about 45% of concurrent creates answered
  503 on the e2e stack, on 0.6.17 as well. Run the decision and the handler
  in one thread, or take the hold in the handler, and race it with more
  waiters than `THREAD_POOL`. Until then a task update that moves no link
  holds no parent (`work.hold_task_parents`), so a milestone relink or
  adoption can change the project type its policy decision read.

- **A nested schema scope resets the search path to public** -
  `db.schema_scope` resets to `public` on exit instead of to the outer
  scope's path. Inside `ExtensionStore.transaction()`, a core `db.*` call
  before the block's first store statement resolves against the extension's
  schema (`relation "tasks" does not exist`), and the same call after one
  resolves against `public`. Store statements are not affected: each sets
  its own path. Restore the outer path on exit, and pin a core call on both
  sides of a store statement.

## Found by the review of routines (2026-09-29)

- **The evidence-gap rule counts a routine's weekly acceptances** -
  `insights._r_evidence_gap` flags an accepted delegation with no worklog
  note, and a sweep that finds nothing due often files none, so one routine
  can fire the rule every week. The rule is the demand probe for the
  evidence-pack spec, and repetition inflates its rate the way D11 of
  `docs/intent/routines.md` describes for trust. Trigger: the finding
  names a task that carries `routine_id`. Then count those apart, or leave
  them out of the probe.
- **The routines list has no page limit** - `GET /api/routines` returns
  every routine the reader can see. Only active routines are capped (25 per
  owner), and a paused one never fires. Trigger: a reader's list passes 100
  routines.

## From the external-repo discovery (2026-09-28)

Twenty-four external repositories were read against FEATURES and this
file. The hardening branch `fix/trust-loop-and-hardening` shipped what
was built. Everything below is open.

**Agent loop, not built.** Each waits on a trigger the new wake outcome
codes can now show.

- **A closing nudge for a wake turn that files nothing** [S] - at most one
  follow-up call asking for `report_progress`, `raise_blocker` or
  `submit_for_acceptance` through the real tool interface, never by parsing
  text. Skipped on a limit stop and on mock. Trigger: `nothing_filed` is a
  common wake outcome. Model: hermes `agent/turn_stop_gates.py`.
- **A tool-loop guard for unattended turns** [S] - a Strands hook that stops
  a turn repeating one call (or an A,B,A,B cycle) and names `loop_detected`
  as its stop reason. Trigger: a wake turn stops at `limit_turns` while
  repeating a call. Model: hermes `agent/tool_guardrails.py`.
- **A stall latch across daily runs** [S] - the daily run skips a task
  whose last two runs filed nothing and that no human touched since.
  Trigger: job outcomes show repeated `nothing_filed` for one agent.
- **Base values on update proposals** [S-M] - store the payload keys' values
  at filing, and at approval name a field a teammate changed since. The diff
  already shows current → proposed; it cannot say the current value is newer
  than the proposal. Trigger: a reviewer approves over a newer edit.
  Document edits already carry one: `base_revision`, checked at approval
  (`docs/intent/document-revisions.md`, D4 and D5).
- **Reset a shared-chat agent's session when a person joins** [XS-S] -
  `_AudiencePolicy` checks each read against the current members, but the
  model session keeps raw tool results from before the join. Matters only
  with workplace policy extensions. Model: buzz information-flow design,
  "Membership changes".
- **Mark each remote MCP result as outside content** [S] - the system prompt
  says it; a per-result marker would carry it into the context. Trigger: a
  deployment that runs `SKEIN_AGENT_REVIEW=0` with system MCP write tools.

**Memory, not built.**

- **A recalled-memory receipt** [S] - name the memories that steered a
  turn, linked to Agents → Memory. Trigger: a person asks which memory
  steered an answer. Model: honcho `utils/evidence.py`.
- **Memory upkeep as proposals** [M] - `review_by` on team and engagement
  memories and an overlap hint, every merge or delete a proposal. Trigger:
  a stale memory steers a wrong answer.

**Existing surfaces, small.**

- **Tell the person who typed a waiting-on edge when its target finishes**
  [S] - blockers already do this; a finished task, an answered question and
  a kept promise do not. It answers the 2026-08-09 diagnosis that edges give
  their typist nothing back.
- **A "Gone quiet" fold in My Day → Your work** [XS-S] - the reader's own
  non-urgent, uncommitted, untouched tasks, folded with a reason line.

**Engineering practice, not adopted.**

- **Ratchets on lowered bars** [S each] - counts of suppression comments
  (`type: ignore`, `pytest.mark.skip`, `eslint-disable`, excluding the
  intended `noqa: S608`), swallowed `except Exception` without
  `db.savepoint()`, and a size cap an oversized file cannot grow past.
  Models: agent-skills floor-guard, jcode swallowed-error budget, buzz
  file-size gate. Trigger: an agent-written skip or suppression reaches main.
- **A review-convergence rule** - every finding goes in the first review;
  later rounds check only earlier blockers and defects the fixes added; a
  blocker needs a realistic failure scenario. Model: buzz `AGENTS.md`.
- **Trust-loop laws** [S] - one MUST per law and one pinning test each
  ("only the sponsor's verdict ends a delegation", "completion_unknown is
  never retried"), lifted out of long FEATURES rows. Model: berd `LAWS/`.
- **Four tests that read source text** [S] - `test_persona_manifest.py`,
  `test_privacy.py`, `test_policy_axis.py`, `test_bounded_routes.py` assert
  substrings of code; convert them to behavior checks.
- **An opt-in eval with a real model on seeded data** [M] - graded on end
  state (where the write lands, who is notified), regression tasks once and
  workflow tasks three times. A dev tool, never a CI gate. It is the shape
  the deferred live consult eval needs before live traffic exists. Model:
  buzz `benchmarks/buzz-dataset`.

## Left by the test, docs and backlog audit (2026-11-11)

The audit read about two thirds of the test suite line by line and found
2-4% of tests weak. The ones that could not fail for the thing they name
were repaired in the same pass. What follows was found and not repaired.

- **Three state-walk specs test the session screen, not the pages** [M] -
  `frontend/e2e/responsive.spec.ts` "a page that is still loading claims
  nothing yet", "a truly empty workspace says so without breaking" and "a
  dead backend says so, and claims nothing" intercept `**/api/**`, which
  holds or fails `/api/auth/session` too. `SessionBoundary` then never
  mounts a page, and every per-page check passes on the session screen.
  Let `/api/auth/*` fall through, and assert a positive anchor on each page
  before the negative check. Established from the code path, not from a run.
- **`e2e/long-words.spec.ts` measures a page it never confirms** [S] - two
  fixed waits stand in for the mock agent's reply. Wait for the "Queued ...
  for human review" line and for the token on `/review` before measuring.
- **`activity-task-refs.test.tsx` uses rows no instance emits** [S] -
  `mint_key` is `create_api_key`, the `delete_chat` detail is `thread {id}`,
  and the `report_progress` detail is `task #N <note>`. `complete_task` and
  `delegate_task` of `TASK_ACTIONS` have no case. AGENTS.md cites this file
  as the example of real fixtures.
- **Layout claims asserted as class names in jsdom** [S] -
  `portfolio-loading`, `settings-identity`, `chat-search`,
  `dashboard-register-controls` and six "keeps visible labels" tests assert
  a class where only a browser can prove the layout. Move the claims to
  `responsive.spec.ts`.
- **The version ceiling `0.7.0` is a literal in 25 test files** [S] - every
  test module that builds an extension declares
  `maximum_core_exclusive="0.7.0"`, and each fails at registry build the day
  the core becomes 0.7.0. Derive it in one shared helper.
- **Backend tests that pin less than their name says** [M] -
  `test_cli.py` (the outbox row with no owner, a `suppress(SystemExit)`, a
  mocked `cli.api`), `test_intervention.py` (the dispositioned finding is
  never in the queue), `test_insights.py` (the small-n gate),
  `test_agent_runner.py` (once per week with no clock moved),
  `test_retention.py` (rows 400 days old against 90- and 365-day horizons),
  `test_acceptance_evidence.py` (the member who does read the worklog),
  `test_shared_chat_agents.py` (a re-add with shared history, the claim
  scan's second page, fixed 50 ms sleeps, 1-second waits),
  `test_crews.py`, `test_api.py`, `test_briefing.py`, `test_personas.py`,
  `test_packaging.py`, `test_engagements.py`, `test_flock_turns.py`,
  `test_users.py`, `test_questions.py`, `test_write_origin.py`, and
  `test_rest_errors.py::test_api_tester_regressions`, which is named for a
  review pass and mixes five behaviors.
- **Half the largest test files were not read** [M] - only pattern-scanned:
  `test_extension_policy.py`, `test_extension_composition.py`,
  `test_extension_workflows.py`, `test_forge.py`, `test_integrations.py`,
  `test_public_extension_contracts.py`, `test_oidc.py`,
  `test_mcp_servers.py`, `test_mcp_remote.py`, the three `test_model_*`
  files, `test_policy_concurrency.py`, `test_prepare_release.py`, and about
  160 of the 184 `frontend/__tests__` files.
- **The legacy file-session import still runs** [S] - `main.py` calls
  `import_file_sessions()` at boot, `chat_threads.py` globs
  `config.SESSIONS_DIR` on every thread delete, and `config.py` creates the
  directory. File sessions predate the PostgreSQL move, so no live database
  can need the import. Remove the three.
- **Nine `shortcut:` markers, seven with no backlog row** [S] -
  `agent_wakeups.py`, `comments.py`, `documents.py` (two), `review.py`,
  `schedule.py`, `runtime-provider.tsx`, `shared-chat.tsx`. Each names its
  own upgrade trigger in place.
- **Three security suppressions carry no reason** [S] - `cli/skein_cli.py`
  (S603), `scripts/check-session-upgrade.py` (S603) and
  `scripts/validate_release_run.py` (S310).
- **`renovate.json` has never run** - it waits on the Gitea instance
  (TODO.md). An owner decision: enable Renovate there, or delete the file
  with the two comments that cite it.

## Found by the pre-merge council (2026-12-23)

- **A late flock writes into a new chat with the same id** - the owner
  deletes a chat while a flock answers, then starts one with the same id (the
  default chat keeps its id). `flocks.record_trace`, `chat_threads.log_message`
  and `session_log._append_exchange` see the owner's chat and add the old
  exchange to it. Bind these writes to the id of the turn's own message.
- **The receipt of a slower recovery time prints raw data** - a finding of the
  `mttr_regression` rule reads `current: {'n': 9, 'median_hours': 30.0, 'p85_hours':
  30.0}` in the manager queue. `intervention._finding_receipt` has words for a list and a
  stored row, and none for a group of numbers.
- **Crew text in an agent's own inbox does not mark the turn** - `my_agent_inbox`
  and the worklog tool can return a crew task's title and notes, and only
  `read_comments`, `search_notes` and `get_attention` call `note_scoped_read`. A
  later remote call or team proposal can then carry that text out. A mark there
  stops an unattended agent from writing on its own crew task, so decide first
  what such a turn can still do.
- **Five invisible marks hide `fb:`** - when five U+FEFF marks, each with a
  blank after it, come before `fb:`, Python counts five words and
  `private_notes.FB_GUARD` does not match. Quick capture says "private
  feedback", and the line becomes a note for the selected audience. Do not add
  `\ufeff` to the first blank run of the pattern: `\S` matches it too, and 8,000
  marks then hold the server for one second.

## Held back by a dependency (2026-12-23)

- **Move to the fixed Pillow and drop the accepted advisory** [S] -
  `scripts/audit-deps.sh` accepts CVE-2026-137940 (`ImageMath` in Pillow
  13.0.0), which had no fixed release on 2026-12-23. Trigger: a Pillow release
  that names the fix. Then raise the floor in `backend/pyproject.toml`, move
  the three locks, and remove the acceptance with its test.
- **Move Claude to API version 2026-10-21** - `backend/pyproject.toml` caps
  `anthropic` below 2, because version 2 sends that API version and it refuses
  `temperature`, `top_p` and `top_k` for each model. A persona manifest, a
  model entry and `SKEIN_MODEL_PARAMS` can set them. Claude 4.7 and later
  accept only the defaults already, so the loss is on 4.6 and earlier. Decide
  what a stored temperature does then, and remove the cap.
- **Move to the replacements that Strands 2 needs** - `backend/pyproject.toml`
  caps `strands-agents` below 2. Version 2 removes the `conversation_manager`
  parameter, `ContextOffloader` and `FileSessionManager`, and the newest 1.x
  warns about each. Trigger: a release date for version 2. Then use its
  `context_manager` in `agents/team_agent.py` and qualify stored sessions with
  `scripts/check-session-upgrade.py`.
