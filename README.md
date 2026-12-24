<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/site/img/banner-dark.png">
  <img src="docs/site/img/banner-light.png" alt="Twelve strands running as one formation, one leading, trading places as they go">
</picture>

# Skein

**Many strands. One formation.**

A skein is two things: a coil of yarn - many strands wound together so they
pull as one - and a flock of geese flying in V-formation, where the lead
rotates and every bird's lift carries the one behind it. That's this team:
humans and AI agents drafting off each other, earning turns at the front,
receipts shown at every checkpoint.

Skein is a self-hosted coordination harness for an AI-enabled strike team -
engagements, milestones, tasks, blockers, questions, decisions, standups,
intake triage, a knowledge base, and a team calendar, shared between people
and their agents.

Built on the [Strands Agents SDK](https://github.com/strands-agents/sdk-python)
(backend agents) and [assistant-ui](https://github.com/assistant-ui/assistant-ui)
(chat frontend). **Works fully without API keys** - every feature has a
deterministic core; connecting a model provider (a signed-in Ollama daemon is
enough) upgrades the experience.

## Surfaces

The nav has five destinations. Each one groups the routes under it, and every
URL is directly linkable.

| Nav | Routes | What it is |
|---|---|---|
| **My Day** | `/` | What changed and what needs *you*, in under 30 seconds |
| **Chat** | `/chat` | Chief-of-Staff agent, streaming. The mock provider works keyless. Type `/as <persona>` to switch heads - see [The Bench](docs/PERSONAS.md) - or `/flock <flock>` to ask several at one time, see [Flocks](docs/FLOCKS.md) |
| **Work** | `/planning` | The Monday ritual in one read: last week's kept-% and carryover, this week's draft, capacity ahead, intake awaiting triage, open threads with people outside the team, one commit |
| | `/portfolio` | Engagement health (R/Y/G with receipts), weekly commitment line, capacity conflicts, flow metrics, slip forecast, commitments, exec readout |
| | `/calendar` | Meetings, due dates and time away on a month grid, on the team clock. A meeting lists what came out of it, and its agenda links the records it names |
| | `/dashboard` | Engagements · blockers · capacity · milestones · tasks · Q&A · decisions · standups · notes |
| | `/insights` | Findings feed with click-through receipts, and team-rolled trends (MTTR, automation ratio, adoption, token spend) |
| | `/artifacts` | Reports: every digest, week brief, close-out, readout and handoff, rendered |
| **Inbox** | `/review` | Approve or reject proposed changes. This is the agent approval gate |
| | `/intake` | Engagement front door - submit → RICE-lite score → accept/defer/decline → what-if staffing |
| | `/ingest` | Paste meeting notes. A deterministic pass turns them into proposals you batch-approve |
| **Team** | `/agents` | Agents as teammates - mission control, authority matrix, trust scores, agent inboxes |
| | `/people` | Manager layer - 1:1 briefs and the private feedback journal. Needs strong sign-in. The records leave the `private` schema only in the local database dump, the author's own export, and a merge both accounts agreed to |
| | `/charter` | Decisions filtered to the charter category, each with a `review_by` date |
| | `/activity` | The provenance ledger as one sentence per row, hash-chained and tamper-evident |
| - | `/guide` | [Field guide](docs/FIELD-GUIDE.md) - every shipped feature as a card you tie by using it. The "what's new" surface |
| - | `/settings` | Name, theme, API key, growth interests, team roster |
| Ctrl+K anywhere (⌘K on a Mac) | - | Focus search in the top bar |
| Capture button | - | Quick capture. Freeform text auto-routes to task, question, note, decision, blocker, promise (`promised:`), awaiting (`awaiting:`), request (`req:`), or private feedback (`fb:`) |

## Architecture

```
backend/   FastAPI + Strands Agents + PostgreSQL (migrations, full text search)
  ├─ app/services/   ALL business logic - the single write path
  ├─ app/routes/     REST (human writes) + /api/chat SSE (agent writes)
  ├─ app/tools/      65 Strands @tool wrappers over the same services
  ├─ app/agents/     Chief of Staff + planner sub-agent + keyless mock agent
  ├─ app/core_migrations/ numbered SQL, applied at startup (schema_version)
  ├─ playbooks/      YAML project-class templates (prototype, incident, migration)
  ├─ personas/       the bench: one markdown file per specialist persona
  ├─ flocks/         YAML groups of personas, called with one message
  └─ data/           gitignored: artifacts/, backups/, exports/ (no database - that is PostgreSQL)

frontend/  Next.js 16 + @assistant-ui/react + Tailwind
```

Workplace deployments can compose trusted private modules without changing
this source tree. The backend accepts explicit typed contributions for routes,
jobs, policy, identity, tools, specialists, events, extension-owned migrations,
and workflow actions. The frontend accepts trusted build-time navigation and
dashboard contributions. Skein does not find that code: the private
composition root starts Skein and hands it the module list, so an upgrade
never meets a local edit. Start with the
[workplace setup guide](docs/SETUP.md). Then read
[how it works](docs/EXTENSIONS.md#how-it-works) for the model and the write
path. Use [extension authoring](docs/EXTENSIONS.md) for the contracts and the
[fictional Atlas package](examples/workplace-extension/README.md) for a worked
example.

Key mechanics:

- **Provenance everywhere** - every record carries `origin`
  (`human | agent | agent_verified`) and `created_by`. Each service mutation
  emits an activity entry.
- **A tamper-evident ledger** - each chained activity row commits to its content
  and predecessor with SHA-256. The append transaction stores the live tip.
  A nightly job verifies the new suffix and records the verified tip. A daily
  rule verifies the full chain. Detection is not prevention. Read the
  [claim boundaries](docs/FEATURES.md#activity-ledger-claim-boundaries).
- **Approval gate** - on by default: agent writes become `pending_changes`
  proposals that humans approve in `/review`. Per-(agent, entity) grants in
  the authority matrix open direct writes deliberately; `SKEIN_AGENT_REVIEW=0`
  opts the whole deployment out.
- **Programmatic automation** (no LLM): blocker auto-extraction from standups,
  hourly escalation sweep, RICE-lite intake scoring, rule-based quick capture,
  full-text workspace search, deterministic daily digest, playbook instantiation
  with lessons surfaced at kickoff, handoff package generation, daily backups,
  engagement health scoring, flow metrics, slip forecasting, auto-drafted
  weekly plans, decision half-life sweeps, versioned context packs.
- **Authority matrix & trust** - per (agent, entity) authority
  (`autonomous | notify | review | forbidden`) enforced in the tool gate;
  trust scores computed from review verdicts suggest (never auto-apply)
  promotions. Tasks delegate to agents with a required human sponsor.
- **LLM layer (connect keys later)** - conversational Chief of Staff, planner
  that adapts playbooks, digest narration, optional semantic search
  (`SKEIN_EMBEDDINGS=1` - keyless via `SKEIN_EMBED_PROVIDER=ollama`, or
  openai/openai_compatible), token usage accounting per thread/model.

## Run with Docker (recommended for the team)

```bash
docker compose up --build -d     # backend :8000 + frontend :3000, data in a named volume
docker compose exec backend python seed.py   # optional demo data
docker compose logs -f backend               # watch migrations + scheduler start
# For key-based browser sign-in, mint the FIRST key out of band.
# Enter it once in Settings; the browser keeps an HttpOnly session, not the key:
docker compose exec backend python -m app.bootstrap_key <name>
```

If another app already uses port 3000 on the host, pick another frontend
port:

```bash
SKEIN_FRONTEND_PORT=3100 docker compose up --build -d   # UI at :3100
```

The database lives in the `skein-db` volume. Artifacts and daily backups
live in `skein-data`. Configure via `backend/.env`, which is picked up
automatically - a backend env change needs only `docker compose up -d`
again, not a rebuild. `SKEIN_HOST`, `SKEIN_API_TOKEN` and
`SKEIN_FRONTEND_PORT` are baked into the frontend bundle and DO need
`--build`.

**Ollama in Docker:** a container's `localhost` is not the host, so compose
overrides `SKEIN_OLLAMA_HOST` to `http://host.docker.internal:11434`
(mapped to the host gateway) - the host's signed-in Ollama daemon, including
`*-cloud` models, works from inside the container. **But default Ollama
installs bind 127.0.0.1 only**, which the gateway can't reach. Either fix the
daemon (`sudo systemctl edit ollama` → `Environment="OLLAMA_HOST=0.0.0.0"`)
or, without root, run the bundled bridge (`ops/ollama-bridge.py`, installable
as a user systemd service) and point at port 11435. The bridge listens on the
Docker gateway address only (`BRIDGE_LISTEN`, default `172.17.0.1`): the
Ollama API has no authentication, so a wider listen address or the daemon's
own `OLLAMA_HOST=0.0.0.0` publishes model management to every peer that can
reach the host.

A combined example - frontend port in use AND a loopback-only Ollama daemon
behind the bridge:

```bash
SKEIN_FRONTEND_PORT=3100 \
SKEIN_OLLAMA_HOST=http://host.docker.internal:11435 \
docker compose up --build -d
# UI: http://localhost:3100 · API: http://localhost:8000
```

**Backup mirror in Docker:** the mirror path from `backend/.env` doesn't
exist inside the container; uncomment the `/backup-mirror` volume + env lines
in `docker-compose.yml` to mount your NAS path and re-enable it.

For a ~10-person team this single-box setup is deliberate: one PostgreSQL
container handles this write volume without noticing, and one backend
container means exactly one scheduler.

**Security model, stated plainly** (report a vulnerability as [SECURITY.md](SECURITY.md) describes): `SKEIN_AUTH_MODE` picks it. Unset, it
is `api-key` - a deployment that never chose a mode refuses every request
rather than trusting a header. `trusted-header` is a trusted name picker
(`X-User`) for local dev and trusted networks - teammates, not strangers;
the dev entry points (`scripts/skein.sh`, docker-compose, the e2e runner)
opt into it for you. `SKEIN_API_TOKEN` adds a shared bearer token there, but it is
baked into the frontend's public JS bundle, so anyone who can load the UI can
read it - it keeps out network scanners, not people who can reach port 3000.
`api-key` mode accepts a personal `sk-skein-` bearer key or a browser session
established from one. `oidc` mode validates IdP-issued JWTs in-process, and the web app signs in against
the same provider with authorization code + PKCE - register it as a public
client with `<origin>/auth/callback` as the redirect URI, then set
`SKEIN_OIDC_CLIENT_ID`. Admin surfaces
(roster, key visibility, authority, backups, export) are held to
`SKEIN_ADMINS` / an IdP admin group. To expose this beyond a trusted network
today, put both services behind an authenticating reverse proxy, such as
Tailscale or Caddy + SSO. Local database dumps share `skein-data` with artifacts,
while live PostgreSQL uses `skein-db`. The optional mirror contains the core
`public` schema and needs database-grade protection. Back up the artifact
volume independently.

Known-and-accepted within that model (documented so nobody rediscovers them
as surprises): the REST write path does not pass through the agent review
gate or authority matrix - only the tool/MCP paths do - so issue `sk-` keys
to humans, not to agent processes you want gated. The CI webhook
(`/api/webhooks/ci`) requires a personal API key or deployment sign-in. A
shared token with a self-asserted name is not sufficient. If you register a
CI runner with docker access on the host that runs Skein,
keep it push-only - untrusted `pull_request` code must never execute on a
production host. Authority levels can only be set by human identities
(self-service by an agent is refused).

Browser sign-in uses server-held sessions. OIDC browser sign-in requires a
valid `SKEIN_CREDENTIAL_KEY` in the deployment Secret. Use HTTPS and same-site
frontend/API origins, with exact `SKEIN_CORS_ORIGINS`. Browser JavaScript does
not retain provider tokens or personal keys. Existing browser credentials are
cleared on upgrade, so users must sign in again. CLI and automation bearer
keys remain supported. See [Browser sessions](docs/BROWSER-SESSIONS.md).

## Optional integrations - built in, off until configured

| Integration | Turns on when | What you get |
|---|---|---|
| MCP tools | `SKEIN_MCP_SERVERS` (JSON) | GitLab/Linear/etc. tools attached to the real agent |
| Personal MCP servers | `SKEIN_CREDENTIAL_KEY` (Fernet key) | seals the tokens people store for their own MCP servers on Settings → Connections; unset, personal servers can be added without a token only |
| Prebuilt tools | `SKEIN_EXTRA_TOOLS` | Allowlisted [strands-agents-tools](https://github.com/strands-agents/tools) for the real agent: `calculator,current_time,batch,sleep` (keyless). Shell/file/exec tools **and** `http_request`/`use_agent`/`think`/`workflow`/`rss` are deliberately not loadable - see `app/agents/extra_tools.py` for the security rationale |
| Semantic search | `SKEIN_EMBEDDINGS=1` + `SKEIN_EMBED_PROVIDER` | openai (key) · openai_compatible (base URL) · ollama (keyless) - vectors tagged per model |
| OpenTelemetry | `SKEIN_OTEL_ENDPOINT` | Agent traces to Jaeger/Langfuse |
| API auth | `SKEIN_AUTH_MODE` | `api-key` (default - a personal key on every request) · `trusted-header` (`X-User` name picker for dev / trusted networks; the dev entry points set it) · `oidc` (IdP tokens validated in-process). Admin surfaces are held to `SKEIN_ADMINS` / `SKEIN_OIDC_ADMIN_GROUP`; in `trusted-header` mode with neither set every key holder administers, except renaming, merging and deactivating an account and reading other people's data, which take a listed name in every mode |
| Shared token | `SKEIN_API_TOKEN` | Perimeter bearer token, `trusted-header` mode only |

Notification tiers (immediate / digest / passive) and cross-thread agent
memory (`/remember`, `remember`/`recall_memories` tools, auto-injected into
the agent's prompt) work keyless, in-app.

## The developer loop

- **Per-teammate API keys** - your FIRST key is minted out-of-band, on the
  box: `python -m app.bootstrap_key <you>` (or
  `docker compose exec backend python -m app.bootstrap_key <you>`). Minting
  via the API requires an *existing* key, deliberately - on X-User identity
  alone anyone who can reach the API could become anyone. Once you hold one, later keys
  come from `curl -X POST $URL/api/keys -H 'Authorization: Bearer sk-skein-…'
  -H 'Content-Type: application/json' -d '{"label":"cli"}'`. Store the
  `sk-skein-…` once - it is never shown again; keys authenticate and
  *attribute* automation, and satisfy the shared token gate.
- **`skein` CLI** (stdlib-only): `pipx install ./cli`, then
  `skein config --url … --key …` and
  `skein capture|standup|my-day|tasks|blockers|promises|search|ask|attention|week|review|inbox|answer|worklog|absences|eval|context|model|task start|pr-body`.
- **`skein model`** - shows the team-default LLM settings and the source of each value. It never shows credentials, URLs, file paths, or parameter values.
- **`skein eval`** - replays the capture classifier against its labeled
  feedback corpus (`POST /api/feedback`); exits 1 on regressions.
- **`skein context --write AGENTS.md`** - emits the versioned team context
  pack (decisions, health, lessons, conventions) for any agent to load; also
  an MCP resource (`skein://context-pack`).
- **Git trailers** - `skein install-hooks`; commits with `Closes-Task: #12`
  auto-close the task and log the SHA.
- **CI webhook** - point GitHub Actions (or POST `{repo, branch, status, run_url}`)
  at `/api/webhooks/ci`: a red default-branch build files a deduped high-impact
  blocker; green auto-resolves it.
- **MCP server** - your *other* AI agents join the platform. Over HTTP,
  with your personal key (writes act as `<you>-mcp` under review). Put this
  in `.mcp.json` and export `SKEIN_API_KEY`, the variable the CLI reads too:
  `{"mcpServers": {"skein": {"type": "http", "url": "https://<api>/api/mcp-server", "headers": {"Authorization": "Bearer ${SKEIN_API_KEY}"}}}}`
  In-cluster stdio:
  `claude mcp add skein -- env SKEIN_MCP_USER=you-mcp /abs/path/to/backend/.venv/bin/python -m app.mcp_server`
  (a DISTINCT name, never your own - the server reserves it as an agent
  identity, and an agent identity cannot use REST or the private surfaces)
  (needs the local backend install - Docker-only deployments should `uv venv`
  the backend once on the host for MCP use; run `skein install-hooks` inside
  each work repo you want git-trailer sync in)
  exposes `get_my_day`, `capture`, `create_task`, `log_decision`,
  `search_workspace`, `add_blocker`, `remember`, `my_inbox`,
  `portfolio_health`, `get_context_pack`, and more against the same DB.

## Delight & team pulse

Ship an engagement → confetti + recap card + team notification. Long-lived
blockers get a funeral (🪦 "It fought hard. It lost."). The digest opens with
a date-seeded line the whole team shares - and goes straight-faced whenever
something is escalated. The dashboard's **Team pulse** tracks season-scoped,
team-level stats only (standup chain, blocker speedruns, ships, lessons) -
deliberately no individual leaderboards.

## Setup

Prerequisites: Python 3.12+, Node 22, PostgreSQL 17,
[uv](https://github.com/astral-sh/uv), and pipx (for the CLI).

```bash
# backend
cd backend
uv venv .venv && uv pip install -e ".[dev]" --python .venv/bin/python
cp .env.example .env                       # defaults to the keyless mock provider
.venv/bin/python seed.py                   # optional demo data
.venv/bin/uvicorn app.main:app --port 8000 --reload

# frontend
cd frontend
npm install                                # backend URL defaults to :8000
npm run dev                                # http://localhost:3000

# or both: ./scripts/skein.sh dev      (detached: ./scripts/skein.sh start)
# tests:   cd backend && .venv/bin/pytest  # one deployment-role contract is skipped
# role:    cd backend && SKEIN_ROLE_CONTRACT=1 .venv/bin/pytest -q -n0 tests/test_database_role.py
# hooks:   git config core.hooksPath scripts/hooks   # lint + tests run before every push
```

The role drill needs PostgreSQL 17 `psql`, `pg_dump`, and `pg_restore`, plus a
disposable superuser in `SKEIN_DATABASE_URL`. The Compose app role is intentionally
not sufficient for this security contract.

Model provider in `backend/.env`:

| Variable | Values | Default |
|---|---|---|
| `SKEIN_MODEL_PROVIDER` | `mock` \| `ollama` \| `openai` \| `openai_compatible` \| `anthropic` \| `bedrock` | `mock` (no keys needed) |
| `SKEIN_MODEL_ID` | any model ID, never allowlisted | per provider (below) |
| `SKEIN_MODEL_BASE_URL` | endpoint for `openai_compatible`; refused on every other provider | - |
| `SKEIN_MODEL_API_KEY` | explicit key, overriding the provider-native one | - |
| `SKEIN_MAX_TOKENS` | output cap - reaches anthropic/ollama/bedrock, **not** the OpenAI family | `4096` |
| `SKEIN_MODEL_PARAMS` | JSON merged into provider parameters (`temperature`, `max_completion_tokens`, …). `model` and `model_id` are refused. Use `SKEIN_MODEL_ID` or the model menu | - |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | credential for the chosen provider | - |
| `SKEIN_OLLAMA_HOST` | local daemon or `https://ollama.com` | `http://localhost:11434` |
| `OLLAMA_API_KEY` | only for direct Ollama Cloud (no local daemon) | - |
| `SKEIN_AGENT_REVIEW` | routes agent writes through /review. Only `0` turns it off | `1` |
| `SKEIN_MODELS` | optional operator-curated model menu; an administrator picks between its entries on Settings → Model (team) - see [docs/FEATURES.md](docs/FEATURES.md) | - |
| `SKEIN_MODELS_FILE` | reads that menu from a mounted YAML file instead. `SKEIN_MODEL_PRICES_FILE`, `SKEIN_MODEL_PARAMS_FILE` and `SKEIN_MCP_SERVERS_FILE` do the same for their settings. Setting both forms of one setting is a fault, never a silent winner | - |

Default model per provider: `gpt-oss:120b-cloud` (ollama) · `gpt-5` (openai) ·
`claude-opus-4-8` (anthropic). **`openai_compatible` and `bedrock` have no
default** and require `SKEIN_MODEL_ID` - the OpenAI-shaped server decides what
it serves, and Bedrock's Claude ids need a region-dependent inference-profile
prefix. `bedrock` needs no key; it uses the ambient AWS credential chain.

`SKEIN_MODEL_BASE_URL` is **refused** on any provider but `openai_compatible`,
and `openai_compatible` never falls back to `OPENAI_API_KEY` - set
`SKEIN_MODEL_API_KEY` explicitly. Both rules exist so a leftover endpoint can
never redirect a paid provider's key to a third-party host.

**`openai_compatible` covers anything speaking the OpenAI wire format** - vLLM,
LM Studio, llama.cpp, OpenRouter, Together, Groq, Azure OpenAI, or a LiteLLM
Proxy in front of everything else:

```bash
SKEIN_MODEL_PROVIDER=openai_compatible
SKEIN_MODEL_BASE_URL=http://localhost:8001/v1
SKEIN_MODEL_ID=whatever-the-server-serves
```

**Why `SKEIN_MAX_TOKENS` skips OpenAI:** the SDK passes params straight into
`chat.completions.create`, and reasoning models (including the `gpt-5` default)
reject `max_tokens` in favour of `max_completion_tokens`. Sending it would turn
a working provider into a hard 400, so cap OpenAI output through
`SKEIN_MODEL_PARAMS={"max_completion_tokens": 2000}` instead.

**Reasoning levels.** A `SKEIN_MODELS` entry can offer named levels (`none`,
`minimal`, `low`, `medium`, `high`, `xhigh`, `max`), each with the exact
request params it sends. An administrator sets the team level on
**Settings → AI runtime → Reasoning (team)**. A person can use another level
in one solo chat with `/reasoning <level>`. The level of the chat wins over
the team level. If the model does not declare that level, the next layer
applies, then the default of the model. Only chat turns use a level. Titles,
plans, summaries, consults, flocks, the unattended runner, and agent turns in
shared chats run without one, because nobody reads that reasoning. The right
params differ per model, not per provider, so the operator writes them:

```yaml
# Anthropic, Claude 4.6 and later: adaptive thinking with an effort.
# budget_tokens is deprecated on 4.6, and 4.7 and later refuse it. Thinking
# refuses a custom temperature on every Claude model, so each thinking level
# removes the temperature that SKEIN_MODEL_PARAMS or a persona sends.
# Some newer models cannot turn thinking off. Leave `none` out for them.
- id: claude-sonnet-4-6
  reasoning:
    none: {thinking: {type: disabled}}
    low:  {thinking: {type: adaptive}, output_config: {effort: low}, temperature: null}
    high: {thinking: {type: adaptive}, output_config: {effort: high}, temperature: null}

# Anthropic, Claude Haiku 4.5: a token budget of 1024 or more, below max_tokens.
- id: claude-haiku-4-5
  max_tokens: 16000
  reasoning:
    medium: {thinking: {type: enabled, budget_tokens: 8000}, temperature: null}

# OpenAI: reasoning_effort. The values it accepts depend on the model.
- id: gpt-5
  reasoning:
    minimal: {reasoning_effort: minimal}
    high:    {reasoning_effort: high}

# OpenRouter through openai_compatible: its reasoning object, in extra_body.
- id: openai/gpt-5
  reasoning:
    low:  {extra_body: {reasoning: {effort: low}}}
    high: {extra_body: {reasoning: {effort: high}}}

# Ollama: think. /api/show lists the values a model accepts (thinking.values).
- id: gpt-oss:120b-cloud
  reasoning:
    low:  {additional_args: {think: low}}
    high: {additional_args: {think: high}}

# Bedrock, Claude: the thinking object, in additional_request_fields.
- id: us.anthropic.claude-haiku-4-5-20251001-v1:0
  max_tokens: 16000
  reasoning:
    medium:
      additional_request_fields: {thinking: {type: enabled, budget_tokens: 8000}}
      temperature: null
```

Things to know before you turn it on:

- A level merges over the entry `params` and `SKEIN_MODEL_PARAMS`. Inside
  `extra_body`, `extra_query`, `additional_args`, `additional_request_fields`
  and `options`, it merges one level deep, so the other fields there stay.
  Every other key it sets replaces the key below it. A `null` removes the key
  it names, at either depth.
- A `budget_tokens` at or above the output cap of the request voids the menu
  at startup, and `/api/health` names the level. Anthropic and Bedrock refuse
  that request unless interleaved thinking is on. The cap is the `max_tokens`
  that the level, the entry `params`, the entry, `SKEIN_MODEL_PARAMS`, and
  `SKEIN_MAX_TOKENS` set, in that order. On `openai` and `openai_compatible`
  the cap is `max_completion_tokens` or `max_tokens` in params, and the check
  runs only when one of them is set.
- Providers bill reasoning as output tokens, and the usage row counts what
  the provider reports. A higher level costs more per turn and takes longer.
- The chat shows the answer, not the reasoning. Skein keeps the reasoning in
  the chat session so that a thinking model can continue its tool calls. The
  OpenAI formatter drops it on replay and logs a warning, which is expected.
- Ollama does not return the thinking text through the SDK. The level still
  changes how the model answers.

A misconfigured provider never takes the app down: it degrades to the
deterministic core, `/api/health` reports `provider_error`, and Team → Agents shows
a red dot with the reason.

**Free real-model tier:** `ollama` needs no API key at all when the box has a
signed-in Ollama daemon (`ollama signin`) - `*-cloud` model IDs are proxied to
Ollama Cloud (free tier available), local model IDs run on-box. Verified
end-to-end: streaming chat, tool calls, and usage accounting.

## Try it (keyless)

- Select **Capture** in the top bar: `blocked on vendor contract` → lands in the blocker register.
- Chat: `/plan incident Payments outage` → engagement + milestones + tasks +
  rituals from the incident playbook, with past incident lessons attached.
- Chat: `/briefing`, `/search cutover`, `/help`.
- `/intake`: submit a request, score it, accept it → engagement appears.
- `POST /api/engagements/{id}/handoff` → markdown handoff package in
  `backend/data/artifacts/`.

## Status & roadmap

Every phase of the [original implementation spec](docs/reviews/2026-07-23-implementation-spec.md), plus the synthesized picks from
four ideation rounds, is **built**: the keyless operating system, the
integrations (MCP both ways, CI, keys, CLI), delight and pulse, the
round-3 operating-system layer (portfolio health, weekly commitment line, flow
metrics, agent delegation and the authority matrix, review analytics and the
eval corpus, decision half-life, commitment ledger, context pack), the manager
layer (private 1:1 notes, meeting ingestion, experiments, finding
dispositions), and the round-4 buzz layer (tamper-evident ledger, activity
feed, turn guard, persona bench, per-turn cost and a budget rule).

| Doc | What it is for |
|---|---|
| [docs/FEATURES.md](docs/FEATURES.md) | What exists. The reference - read this first |
| [docs/ROADMAP.md](docs/ROADMAP.md) | What is next. The only backlog |
| [TODO.md](TODO.md) | Debts taken on purpose, each with the condition that repays it |
| [docs/CORRECTIONS.md](docs/CORRECTIONS.md) | The correction contract every entity must meet |
| [docs/INSIGHTS.md](docs/INSIGHTS.md) | The findings rules and the small-n discipline behind them |
| [docs/FIELD-GUIDE.md](docs/FIELD-GUIDE.md) | The field guide ("knots") and its design constraints |
| [docs/PERSONAS.md](docs/PERSONAS.md) | The Bench - the persona spec |
| [docs/FLOCKS.md](docs/FLOCKS.md) | Flocks - calling several personas with one message |
| [docs/VISIBILITY.md](docs/VISIBILITY.md) | The private / crew / workspace tier model and crews |
| [docs/LEXICON.md](docs/LEXICON.md) | One concept, one word - the decided vocabulary |
| [docs/reviews/](docs/reviews/) | Design rationale - the alternatives that lost, and why. Closed transcripts, indexed in its README. Holds the original phase plan and the 2026-07-24 wave plan |
| [docs/brand/](docs/brand/README.md) | The mark, the tokens, and the asset inventory |

## License

Apache-2.0 - see [LICENSE](LICENSE). [NOTICE](NOTICE) carries the
attribution for the persona definitions adapted from
[agency-agents](https://github.com/msitarzewski/agency-agents) (MIT).
