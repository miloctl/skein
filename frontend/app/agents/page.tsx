"use client";

import { WeakIdentityNotice } from "@/components/weak-identity-notice";
import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";

import { actionError, api } from "@/lib/api";
import { dismissStatus, reportStatus } from "@/lib/status";
import { ManageToggle, useManageMode } from "@/components/manage-toggle";
import { Card } from "@/components/card";
import { FlockDiamond, type FlockTrace } from "@/components/flock-diamond";
import { PeekLink } from "@/components/task-peek";
import { timeAgo } from "@/lib/time";

type Persona = {
  slug: string;
  name: string;
  description: string;
  emoji: string;
  vibe: string;
};

type Authority = {
  agent: string;
  entity: string;
  level: string;
  effective_level?: string;
  review_by?: string | null;
  review_expired?: boolean;
};

type AgentRow = {
  agent: string;
  identity_owner: string;
  delegatable: boolean;
  open_tasks: number;
  pending_proposals: number;
  last_seen: string | null;
  authority: Authority[];
};

type SeasonReadout = {
  season: string;
  days_left: number;
  verdicts: { settled: number; approved: number; rejected: number; strong: number };
  proposals: number;
  authority_changes: { agent: string; entity: string; level: string }[];
  delegations: { started: number; accepted: number };
  by_agent: {
    proposed_by: string;
    proposed: number;
    approved: number;
    rejected: number;
    pending: number;
    routine?: number;
  }[];
  // services/review.py::season_readout: every count above is HAND work, and
  // a routine's acceptances are counted here apart (docs/intent/routines.md D11)
  routine?: {
    verdicts: { settled: number; approved: number; rejected: number };
    proposals: number;
    delegations: { started: number; accepted: number };
  };
};

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

type Trust = {
  agent: string;
  entity: string;
  proposed: number;
  approved: number;
  rejected: number;
  approval_rate: number;
  // counted apart from the hand counts above, and in no streak
  routine_approved?: number;
  routine_rejected?: number;
  recent_streak: number;
  last_verified_verdict: string;
  configured_level?: string;
  current_level: string;
  effective_level?: string;
  review_by?: string | null;
  review_expired?: boolean;
  suggestion: string;
};

type Inbox = {
  agent: string;
  delegated_tasks: {
    id: number;
    title: string;
    description: string;
    status: string;
    priority: string;
    sponsor: string;
    due_date: string | null;
    acceptance_criteria: string;
    check_in_at: string | null;
    milestone_id: number | null;
    engagement_id: number | null;
    awaiting_acceptance: boolean;
  }[];
  open_questions: { id: number; question: string; asked_by: string }[];
  rejected_proposals: {
    id: number;
    entity: string;
    summary: string;
    review_note: string;
  }[];
  notifications: { id: number; message: string }[];
};

const LEVELS = ["autonomous", "notify", "review", "forbidden"];

// API keeps the compact level names; people read what each one means
const LEVEL_LABEL: Record<string, string> = {
  autonomous: "acts alone",
  notify: "acts, then tells you",
  review: "needs approval",
  forbidden: "not allowed",
};

/** With the review gate off, a current `review` grant applies directly.
 *  An expired elevated grant still waits for a human, and `forbidden` still
 *  stops a write. A bare "needs approval" on a current review grant promises a
 *  checkpoint the deployment does not run. gateOn is null while the status
 *  fetch is unsettled - say nothing rather than guess. */
const levelLabel = (
  level: string,
  gateOn: boolean | null,
  always = false,
  forcedReview = false,
) => {
  // "not allowed" is absolute and true in every configuration
  if (level === "forbidden") return LEVEL_LABEL.forbidden;
  // extensions/policy.py::CorePolicy sends ALWAYS_REVIEW entities to review
  // whatever level is stored (only forbidden outranks it), so any other level
  // here means "needs approval" - and a row that renders "acts alone" over a
  // destructive write is the worst lie this card can tell
  if (always) return "needs approval (always)";
  if (forcedReview) return "needs approval";
  if (gateOn === false && level === "review")
    return "needs approval (gate off)";
  return LEVEL_LABEL[level] ?? level;
};

const LEVEL_COLOR: Record<string, string> = {
  autonomous: "bg-ok/15 text-ok",
  notify: "bg-thread/15 text-thread",
  review: "bg-warn/15 text-warn",
  forbidden: "bg-danger/15 text-danger",
};

export default function Agents() {
  const [agents, setAgents] = useState<AgentRow[] | null>(null);
  const [trust, setTrust] = useState<Trust[] | null>(null);
  const [season, setSeason] = useState<SeasonReadout | null>(null);
  const [entities, setEntities] = useState<{ entity: string; label: string }[]>(
    [],
  );
  // served from tools/_gate.py ALWAYS_REVIEW (GET /api/agents/entities):
  // extensions/policy.py::CorePolicy sends these to review whatever level is
  // stored, so the card must never show or offer "acts alone" on them.
  // Hand-typing the list here would let the label drift from the behaviour
  // it describes.
  const [alwaysReview, setAlwaysReview] = useState<string[]>([]);
  const [inbox, setInbox] = useState<Inbox | null>(null);
  // the agent whose inbox is open, held separately from the rows themselves so
  // the section stays mounted while the next agent's rows are in flight. Keyed
  // on `inbox` instead, a slow backend blanks the panel with nothing in its
  // place, and a failed fetch leaves it gone with only a status toast.
  const [inboxFor, setInboxFor] = useState<string | null>(null);
  const [bench, setBench] = useState<Persona[]>([]);
  const [traces, setTraces] = useState<FlockTrace[] | null>(null);
  const [flockRoster, setFlockRoster] = useState<
    { slug: string; emoji: string; description: string; members: { name: string; emoji: string }[] }[]
  >([]);
  const [entity, setEntity] = useState("task");
  const [level, setLevel] = useState("review");
  const [targetAgent, setTargetAgent] = useState("agent");
  const [missionView, setMissionView] = useState<"work" | "all">("work");
  const [busy, setBusy] = useState(false);
  const [identity, setIdentity] = useState<{
    strong: boolean;
    can_administer: boolean;
  } | null>(null);
  const [memories, setMemories] = useState<
    { id: number; topic: string; content: string; user: string }[] | null
  >(null);
  const [forgetting, setForgetting] = useState<number | null>(null);
  // memories with a team proposal filed from this page: the share waits for
  // a teammate, and a second click would only be refused
  const [sharedMemories, setSharedMemories] = useState<number[]>([]);
  const [sharingMemory, setSharingMemory] = useState<number | null>(null);
  const [status, setStatus] = useState<{
    provider: string;
    model: string;
    provider_error: string;
    review_gate: boolean;
    trust_blocked: string;
    runner_agents: string[];
    runner_daily_tokens: number;
    context_strategy: string;
    context_error: string;
  } | null>(null);
  const manage = useManageMode();
  const [mode, setMode] = useState<
    "specialists" | "work" | "authority" | "memory" | "flocks"
  >("specialists");
  const canManageAuthority =
    identity?.strong === true && identity.can_administer === true;
  const missionAgents =
    agents?.filter(
      (agent) =>
        missionView === "all" ||
        agent.open_tasks > 0 ||
        agent.pending_proposals > 0,
    ) ?? [];
  // null until the status fetch settles: the authority copy below states a
  // rule that INVERTS with this flag, so guessing it tells the reader the
  // opposite of the truth about who can write without asking
  const gateOn: boolean | null = status === null ? null : status.review_gate;
  // offering a level the gate cannot honour is how the false badge got
  // stored in the first place; the backend refuses it too (set_authority)
  const levelsFor = (ent: string) =>
    alwaysReview.includes(ent) ? ["review", "forbidden"] : LEVELS;
  // one name per entity, served from services/lexicon.py. Falling back to the
  // raw key keeps an unglossed entity LOOKING wrong rather than plausible.
  const entityLabel = (ent: string) =>
    entities.find((e) => e.entity === ent)?.label ?? ent;
  const inboxGeneration = useRef(0);
  const inboxHeading = useRef<HTMLHeadingElement>(null);
  // Every section here must distinguish "unknown" from "empty". Several
  // empty states are CLAIMS - "No reviewed proposals yet", "Nothing
  // remembered yet", "No rules yet - everything needs approval" - and on
  // the page whose job is telling you what the agents may do alone, a claim
  // rendered while the data is unknown is the most expensive wrong answer
  // in the product. Same shape as portfolio.
  const [errors, setErrors] = useState<Record<string, string>>({});

  const load = useCallback(() => {
    // one wording for a failed SECTION, matching app/portfolio/page.tsx -
    // loadError() names the whole page, which is wrong when one card failed
    const fail = (key: string, what: string) => (e: Error) =>
      setErrors((cur) => ({
        ...cur,
        [key]: `Cannot load ${what}. ${actionError(e)}`,
      }));
    const ok =
      <T,>(set: (v: T) => void, key: string) =>
      (v: T) => {
        set(v);
        setErrors((cur) => (key in cur ? { ...cur, [key]: "" } : cur));
      };
    api<AgentRow[]>("/api/agents")
      .then(ok(setAgents, "agents"))
      .catch((e) => {
        fail("agents", "the agents list")(e);
        // the page's headline data: also announce it, so a reader who never
        // scrolls still learns the page is not telling the truth
        reportStatus(`Cannot load the agents list. ${actionError(e)}`);
      });
    api<Trust[]>("/api/agents/trust")
      .then(ok(setTrust, "trust"))
      .catch(fail("trust", "trust scores"));
    api<SeasonReadout>("/api/review/season")
      .then(ok(setSeason, "season"))
      .catch(fail("season", "the season readout"));
    api<{ strong: boolean; can_administer: boolean }>("/api/whoami")
      .then(ok(setIdentity, "identity"))
      .catch(fail("identity", "your identity"));
    api<{
      entities: { entity: string; label: string }[];
      always_review: string[];
    }>("/api/agents/entities")
      .then((r) => {
        ok(setEntities, "entities")(r.entities);
        setAlwaysReview(r.always_review);
      })
      .catch(fail("entities", "the record types an agent can write"));
    api<Persona[]>("/api/personas")
      .then(ok(setBench, "bench"))
      .catch(fail("bench", "the bench"));
    api<FlockTrace[]>("/api/flocks/traces?limit=5")
      .then(ok(setTraces, "traces"))
      .catch(fail("traces", "flock traces"));
    // additive: the roster chips are doors into chat, and a failure here
    // must not blank the traces the card is really about
    api<typeof flockRoster>("/api/flocks")
      .then((rows) => setFlockRoster(Array.isArray(rows) ? rows : []))
      .catch(() => {});
    api<{
      provider: string;
      model: string;
      provider_error: string;
      review_gate: boolean;
      trust_blocked: string;
      runner_agents: string[];
      runner_daily_tokens: number;
      context_strategy: string;
      context_error: string;
    }>("/api/agents/status")
      .then(ok(setStatus, "status"))
      .catch(fail("status", "the model and review-gate status"));
    api<{ id: number; topic: string; content: string; user: string }[]>(
      "/api/memories",
    )
      .then(ok(setMemories, "memories"))
      .catch(fail("memories", "team memory"));
  }, []);

  /** A failed section says so; a section still loading says nothing yet. */
  const failed = (key: string) =>
    errors[key] ? <p className="text-sm text-danger">{errors[key]}</p> : null;

  useEffect(load, [load]);
  useEffect(() => {
    if (inboxFor) inboxHeading.current?.focus();
  }, [inboxFor]);

  const closeInbox = () => {
    ++inboxGeneration.current; // a late response must not reopen the closed inbox
    setInboxFor(null);
    setInbox(null);
  };

  const openInbox = (agent: string) => {
    const g = ++inboxGeneration.current;
    setInbox(null);
    setInboxFor(agent);
    api<Inbox>(`/api/agents/${encodeURIComponent(agent)}/inbox`)
      .then((r) => {
        if (g === inboxGeneration.current) setInbox(r); // last click wins
      })
      .catch((e) => {
        // close the section too, or it holds "Loading…" for good
        if (g === inboxGeneration.current) setInboxFor(null);
        reportStatus(actionError(e));
      });
  };

  const changeAuthority = (agent: string, ent: string, lvl: string) => {
    setBusy(true);
    dismissStatus();
    api("/api/agents/authority", {
      method: "POST",
      body: JSON.stringify({ agent, entity: ent, level: lvl }),
    })
      .catch((e) => reportStatus(actionError(e)))
      .finally(() => {
        setBusy(false);
        load();
      });
  };

  const setAuthority = () => {
    const agent = targetAgent.trim();
    if (!agent) {
      reportStatus("Agent name is required.");
      return;
    }
    changeAuthority(agent, entity, level);
  };

  return (
    <main
      id="content"
      tabIndex={-1}
      className="mx-auto w-full max-w-5xl xl:max-w-6xl p-4 sm:p-6"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <h1 className="mb-1 font-display text-[24px]/[1.15] font-semibold tracking-[-0.01em] text-ink">
          Agents
        </h1>
        <ManageToggle />
      </div>
      <p className="mb-6 max-w-3xl text-sm text-ink-3">
        The bench, mission control, authority, and trust - agents earn autonomy
        through review verdicts. Humans hold every switch.
      </p>
      {errors.status && (
        <p className="mb-4 rounded-xl border border-danger/30 bg-danger/10 px-4 py-2.5 text-xs text-danger">
          {errors.status}
        </p>
      )}
      {status && (
        <div className="mb-4 space-y-2 text-xs text-ink-2">
          <p className="flex flex-wrap items-center gap-x-4 gap-y-1">
          <span>
            <span
              aria-hidden
              className={
                "mr-1.5 inline-block size-2 rounded-full " +
                (status.provider_error
                  ? "bg-danger"
                  : status.provider === "mock"
                    ? "bg-line-strong"
                    : "bg-ok")
              }
            />
            {status.provider_error
              ? `Model misconfigured - ${status.provider_error}. Running deterministic until it is fixed.`
              : status.provider === "mock"
                ? "Deterministic mode - no AI model connected. Chat commands and quick capture still work."
                : `Model: ${status.model} (${status.provider})`}
          </span>
          <span>
            {status.review_gate
              ? "Review gate on - every agent write waits in Inbox → Approvals"
              : "Review gate off - current grants write directly. Expired elevated grants still wait."}
          </span>
          </p>
          {/* Settings can override the strategy despite an env fault, so the
              effective strategy and its configuration error must both remain. */}
          {status.context_strategy && (
            <details>
              <summary className="cursor-pointer text-ink-3">Runtime details</summary>
              <p className="mt-1">
              {status.context_strategy === "summarize"
                ? "Long chats: older messages are summarized (costs one extra model call each time)"
                : "Long chats: oldest messages are dropped"}
              </p>
            </details>
          )}
          {status.context_error && (
            <span className="text-danger">
              {`Agent settings: ${status.context_error} Correct each value in .env, then restart the server.`}
            </span>
          )}
        </div>
      )}
      <div role="group" aria-label="Agents view" className="mb-4 flex flex-wrap gap-1.5">
        {(
          [
            ["specialists", "Specialists"],
            ["work", "Active work"],
            ["authority", "Authority & trust"],
            ["memory", "Memory"],
            ["flocks", "Flocks"],
          ] as const
        ).map(([value, label]) => (
          <button
            key={value}
            type="button"
            aria-pressed={mode === value}
            onClick={() => {
              setMode(value);
              if (value !== "work") closeInbox();
            }}
            className={
              "rounded-full px-3 py-1 text-xs " +
              (mode === value
                ? "bg-thread-solid font-medium text-white"
                : "text-ink-2 hover:bg-raised")
            }
          >
            {label}
          </button>
        ))}
      </div>
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        {errors.bench && (
          <section
            hidden={mode !== "specialists"}
            className="mb-4 rounded-xl border border-line bg-card p-4 skein-card"
          >
            <h2 className="mb-1 skein-section-title text-ink-3">
              The bench
            </h2>
            {failed("bench")}
          </section>
        )}
        {bench.length > 0 && (
          <section
            hidden={mode !== "specialists"}
            className="rounded-xl border border-line bg-card p-4 skein-card md:col-span-2"
          >
            <h2 className="mb-1 skein-section-title text-ink-3">
              The bench
            </h2>
            <p className="mb-3 text-xs text-ink-3">
              Choose a specialist to ask in Chat. After their first use,
              specialists also appear in Active work.
            </p>
            <ul className="divide-y divide-line">
              {bench.map((p) => (
                <li key={p.slug} className="py-3">
                  <div className="flex items-baseline justify-between gap-3">
                    <h3 className="text-sm font-semibold text-ink">{p.name}</h3>
                    <Link href={`/chat?as=${p.slug}`} className="shrink-0 text-sm font-medium text-thread underline">
                      Chat<span className="sr-only"> with {p.name}</span>
                    </Link>
                  </div>
                  <p className="mt-1 text-sm text-ink-2">{p.description}</p>
                  <details className="mt-2 text-xs text-ink-3">
                    <summary className="cursor-pointer">Details</summary>
                    <code className="mt-1 block">/as {p.slug}</code>
                    {p.vibe && <p className="mt-1 italic">{p.vibe}</p>}
                  </details>
                </li>
              ))}
            </ul>
          </section>
        )}
        <Card title="Mission control" className={mode === "work" ? "" : "hidden"}>
          {agents !== null && agents.length > 0 && (
            <div
              role="group"
              aria-label="Agent list"
              className="mb-3 flex gap-1 border-b border-line pb-3"
            >
              {(["work", "all"] as const).map((view) => (
                <button
                  key={view}
                  type="button"
                  aria-pressed={missionView === view}
                  onClick={() => setMissionView(view)}
                  className={
                    "rounded-lg px-2.5 py-1 text-xs " +
                    (missionView === view
                      ? "bg-thread/15 font-medium text-thread"
                      : "text-ink-2 hover:bg-raised")
                  }
                >
                  {view === "work" ? "Has work" : "All agents"}
                </button>
              ))}
            </div>
          )}
          {agents === null ? (
            errors.agents ? (
              failed("agents")
            ) : (
              <p className="text-sm text-ink-3">Loading…</p>
            )
          ) : agents.length === 0 ? (
            <p className="text-sm text-ink-3">
              No agent identities yet - delegate a task or let the chat agent
              write something.
            </p>
          ) : missionAgents.length === 0 ? (
            <p className="text-sm text-ink-3">
              No agent has an open task or a pending proposal.
            </p>
          ) : (
            <ul className="space-y-3 text-sm">
              {missionAgents.map((a) => (
                <li
                  key={a.agent}
                  className={
                    inboxFor === a.agent
                      ? "rounded-lg border border-thread-solid/40 bg-thread/5 p-2"
                      : "p-2"
                  }
                >
                  <div className="flex items-center justify-between">
                    <span className="font-medium">{a.agent}</span>
                    <button
                      aria-label={`${inboxFor === a.agent ? "Close" : "Open"} inbox for ${a.agent}`}
                      aria-expanded={inboxFor === a.agent}
                      // only the open row may point at #agent-inbox: the
                      // section is unmounted for every other row, and an
                      // aria-controls naming an absent id is a dead reference
                      // a screen reader offers the user and cannot follow
                      aria-controls={
                        inboxFor === a.agent ? "agent-inbox" : undefined
                      }
                      onClick={() =>
                        inboxFor === a.agent ? closeInbox() : openInbox(a.agent)
                      }
                      className="rounded bg-raised px-2 py-0.5 text-xs hover:bg-line"
                    >
                      inbox
                    </button>
                  </div>
                  <p className="text-xs text-ink-3">
                    {a.open_tasks === 0 && a.pending_proposals === 0
                      ? "idle - nothing assigned, nothing pending"
                      : `${a.open_tasks} open task${a.open_tasks === 1 ? "" : "s"} · ${a.pending_proposals} pending proposal${a.pending_proposals === 1 ? "" : "s"}`}
                    {a.last_seen && ` · last seen ${timeAgo(a.last_seen)}`}
                  </p>
                  {a.authority.length > 0 && (
                    <p className="mt-1 flex flex-wrap gap-1">
                      {a.authority.map((au) => {
                        const effective = au.effective_level ?? au.level;
                        return (
                          <span
                            key={au.entity}
                            title={`${au.entity}: configured ${au.level}, effective ${effective}${au.review_by ? `, review date ${au.review_by}` : ""}`}
                            className={`rounded-full px-2 py-0.5 text-xs ${LEVEL_COLOR[effective] ?? "bg-raised text-ink-2"}`}
                          >
                            {entityLabel(au.entity)}:{" "}
                            {levelLabel(
                              effective,
                              gateOn,
                              alwaysReview.includes(au.entity),
                              au.review_expired,
                            )}
                          </span>
                        );
                      })}
                    </p>
                  )}
                </li>
              ))}
            </ul>
          )}
        </Card>

        {mode === "work" && inboxFor && (
          <section
            id="agent-inbox"
            aria-labelledby="agent-inbox-heading"
            aria-busy={inbox === null}
            className="rounded-xl border border-line bg-card p-4 skein-card"
          >
            <h2
              id="agent-inbox-heading"
              ref={inboxHeading}
              tabIndex={-1}
              className="mb-3 skein-section-title text-ink-3"
            >
              Inbox - {inboxFor}
            </h2>
            <WeakIdentityNotice className="mb-2" />
            {inbox === null ? (
              <p className="text-sm text-ink-3">Loading the inbox…</p>
            ) : (
            <div className="space-y-3 text-sm">
              <div>
                <p className="text-xs font-medium text-ink-3">
                  Delegated tasks
                </p>
                <ul className="space-y-2 text-xs text-ink-2">
                  {inbox.delegated_tasks.map((t) => (
                    <li key={t.id}>
                      <p>
                        <PeekLink taskId={t.id}>
                          #{t.id} {t.title}
                        </PeekLink>{" "}
                        [{t.status}]
                        {t.awaiting_acceptance
                          ? " · waits for the sponsor's verdict"
                          : ""}
                      </p>
                      {t.description && <p>{t.description}</p>}
                      {/* the contract, in the view the agent wakes up on */}
                      {t.acceptance_criteria && (
                        <p>Done means: {t.acceptance_criteria}</p>
                      )}
                      <p className="text-ink-3">
                        Priority: {t.priority} · Sponsor: {t.sponsor || "none"}
                        {t.due_date ? ` · Due: ${t.due_date}` : ""}
                        {t.check_in_at ? ` · Check-in: ${t.check_in_at}` : ""}
                        {t.engagement_id
                          ? ` · Engagement #${t.engagement_id}`
                          : ""}
                        {t.milestone_id
                          ? ` · Milestone #${t.milestone_id}`
                          : ""}
                      </p>
                    </li>
                  ))}
                  {inbox.delegated_tasks.length === 0 && (
                    <li className="text-ink-3">none</li>
                  )}
                </ul>
              </div>
              <div>
                <p className="text-xs font-medium text-ink-3">
                  Rejected proposals (learn from the notes)
                </p>
                <ul className="text-xs text-ink-2">
                  {inbox.rejected_proposals.map((p) => (
                    <li key={p.id}>
                      #{p.id} {p.summary} - &quot;{p.review_note || "no note"}&quot;
                    </li>
                  ))}
                  {inbox.rejected_proposals.length === 0 && (
                    <li className="text-ink-3">none</li>
                  )}
                </ul>
              </div>
              <div>
                <p className="text-xs font-medium text-ink-3">
                  Questions & notifications
                </p>
                <ul className="text-xs text-ink-2">
                  {inbox.open_questions.map((q) => (
                    <li key={q.id}>? {q.question}</li>
                  ))}
                  {inbox.notifications.map((n) => (
                    <li key={n.id}>🔔 {n.message}</li>
                  ))}
                  {inbox.open_questions.length + inbox.notifications.length ===
                    0 && <li className="text-ink-3">none</li>}
                </ul>
              </div>
            </div>
            )}
          </section>
        )}

        <div className={mode === "authority" ? "contents" : "hidden"}>
        <Card title="Authority - what each agent can do alone">
          <p className="mb-2 text-xs text-ink-3">
            {gateOn === null ? (
              "Checking whether the review gate is on…"
            ) : gateOn ? (
              <>
                By default every agent write <b>needs approval</b> (it waits in
                Inbox → Approvals). Promote per entity as trust builds. The
                built-in chat agent is &quot;agent&quot;.
              </>
            ) : (
              <>
                The review gate is off, so current grants write directly. An
                expired elevated grant still waits for a human, and{" "}
                <b>not allowed</b> stops every write.{" "}
                {/* rendered from the served ALWAYS_REVIEW set, never typed here:
                  a hand-written list drifts from _gate.py the moment either
                  the set or a capability phrase changes */}
                {alwaysReview.length > 0 && (
                  <>
                    These still wait for a human:{" "}
                    {alwaysReview.map(entityLabel).join(", ")}.{" "}
                  </>
                )}
                To make <b>needs approval</b> hold for every entity, set{" "}
                <code>SKEIN_AGENT_REVIEW=1</code> and restart the server. The
                built-in chat agent is &quot;agent&quot;.
              </>
            )}
          </p>
          {/* OUTSIDE the gate ternary and outside the alwaysReview guard above:
            identity.force_review outranks both the matrix and
            SKEIN_AGENT_REVIEW, so this holds in every configuration - including
            while the gate state is still unknown. Folded into the ALWAYS_REVIEW
            sentence it would also vanish whenever /api/agents/entities fails,
            which has nothing to do with whether the rule is true. */}
          <p className="mb-2 text-xs text-ink-3">
            In a flock, only <b>not allowed</b> still applies from the levels
            below: every other level becomes a wait in Inbox → Approvals. Skein
            also stops a flock member that tries to work a delegated task or
            make a handoff.
          </p>
          {agents === null ? (
            // grants derive from the agents list: while it is unknown, "No
            // rules yet" would assert a permissive default nobody has checked
            errors.agents ? (
              failed("agents")
            ) : (
              <p className="text-sm text-ink-3">Loading…</p>
            )
          ) : (
            (() => {
              const grants = agents.flatMap((a) =>
                a.authority.map((au) => ({ ...au, agent: a.agent })),
              );
              return grants.length === 0 ? (
                <p className="text-sm text-ink-3">
                  {/* what "no rules" MEANS inverts with the gate, same as the
                  paragraph above - an unqualified "needs approval" here
                  contradicted it on the same screen */}
                  {gateOn === null
                    ? "No rules yet."
                    : gateOn
                      ? "No rules yet - everything an agent writes needs approval."
                      : "No rules yet - so nothing on this page limits an agent."}
                </p>
              ) : (
                <ul className="mb-2 space-y-1 text-sm">
                  {grants.map((g) => (
                    <li
                      key={`${g.agent}-${g.entity}`}
                      className="flex items-center gap-2"
                    >
                      <span className="min-w-0 flex-1">
                        <span className="font-medium">{g.agent}</span>
                        {/* "on {entity}" cannot take a verb phrase - the label
                        names the capability, so the frame supplies no
                        preposition of its own */}
                        <span className="text-ink-3">
                          {" "}
                          · {entityLabel(g.entity)}
                        </span>
                        {g.review_expired ? (
                          <span className="block text-xs text-weld">
                            configured: {levelLabel(g.level, gateOn)} ·
                            effective:{" "}
                            {levelLabel(
                              g.effective_level ?? "review",
                              gateOn,
                              false,
                              true,
                            )}{" "}
                            · review date {g.review_by} passed
                          </span>
                        ) : g.review_by ? (
                          <span className="block text-xs text-ink-3">
                            review by {g.review_by}
                          </span>
                        ) : null}
                      </span>
                      {manage ? (
                        <select
                          value={g.level}
                          disabled={busy || !canManageAuthority}
                          onChange={(e) =>
                            changeAuthority(g.agent, g.entity, e.target.value)
                          }
                          className="rounded border border-line-strong bg-card px-2 py-1 text-xs"
                          aria-label={`Authority for ${g.agent}: ${entityLabel(g.entity)}`}
                        >
                          {levelsFor(g.entity).map((l) => (
                            <option key={l} value={l}>
                              {levelLabel(
                                l,
                                gateOn,
                                alwaysReview.includes(g.entity),
                              )}
                            </option>
                          ))}
                        </select>
                      ) : (
                        <span
                          className={`rounded-full px-2 py-0.5 text-xs ${LEVEL_COLOR[g.effective_level ?? g.level] ?? "bg-raised text-ink-2"}`}
                        >
                          {levelLabel(
                            g.effective_level ?? g.level,
                            gateOn,
                            alwaysReview.includes(g.entity),
                            g.review_expired,
                          )}
                        </span>
                      )}
                    </li>
                  ))}
                </ul>
              );
            })()
          )}
          {manage && (
            <div className="flex flex-wrap items-center gap-2 border-t border-line pt-2 text-sm">
              <p className="w-full text-xs text-ink-3">
                Changing authority needs administrator access and strong
                identity. Use your deployment sign-in or a personal API key.
                {identity === null && !errors.identity
                  ? " Checking identity…"
                  : ""}
              </p>
              {errors.identity && (
                <p className="w-full text-xs text-danger">{errors.identity}</p>
              )}
              <span className="text-xs text-ink-3">New rule:</span>
              {/* the record-type list failed to load, so the select below is
                showing its fallback - say so, or the reader reads a short
                list as "these are the only record types" */}
              {errors.entities && (
                <span className="w-full text-xs text-danger">
                  {errors.entities}
                </span>
              )}
              <input
                value={targetAgent}
                onChange={(e) => setTargetAgent(e.target.value)}
                list="agent-names"
                name="authority-agent"
                aria-label="Agent name"
                disabled={!canManageAuthority}
                className="w-28 rounded border border-line-strong bg-transparent px-2 py-1 text-xs"
                placeholder="agent name"
              />
              <datalist id="agent-names">
                {(agents ?? []).map((a) => (
                  <option key={a.agent} value={a.agent} />
                ))}
                <option value="agent" />
              </datalist>
              <select
                name="authority-entity"
                value={entity}
                aria-label="Record type (task, decision, note)"
                disabled={!canManageAuthority}
                onChange={(e) => setEntity(e.target.value)}
                className="rounded border border-line-strong bg-transparent px-2 py-1 text-xs"
              >
                {(entities.length
                  ? entities
                  : [{ entity: "task", label: "add or change a task" }]
                ).map((e) => (
                  <option key={e.entity} value={e.entity}>
                    {e.label}
                  </option>
                ))}
              </select>
              <select
                name="authority-level"
                value={level}
                aria-label="Authority level"
                disabled={!canManageAuthority}
                onChange={(e) => setLevel(e.target.value)}
                className="rounded border border-line-strong bg-transparent px-2 py-1 text-xs"
              >
                {levelsFor(entity).map((l) => (
                  <option key={l} value={l}>
                    {levelLabel(l, gateOn, alwaysReview.includes(entity))}
                  </option>
                ))}
              </select>
              <button
                disabled={busy || !canManageAuthority}
                onClick={setAuthority}
                className="rounded-lg bg-thread-solid px-3 py-1 text-xs font-medium text-white hover:opacity-90 disabled:opacity-50"
              >
                {busy ? "Setting…" : "Set"}
              </button>
            </div>
          )}
          {!manage && (
            <p className="text-xs text-ink-3">
              Changing these needs Management view, administrator
              access, and strong identity.
            </p>
          )}
        </Card>

        <Card title="Trust - earned from review verdicts">
          {/* without this the card contradicts itself: services/delegation.py
            counts a streak only from reviewed_strong verdicts, so an agent
            reads "1/1 approved (100%) · streak 0" and the manager has no way
            to learn why it never gets promoted */}
          <p className="mb-2 text-xs text-ink-3">
            A streak counts only approvals made with strong identity. A
            self-asserted name does not move an agent toward acting alone. A
            verdict on a delegated task counts in the history, but it does not
            lead to a promotion. The sponsor judges each finished task.
          </p>
          {/* The deployment settings that make a streak unreachable, stated
              where the empty card is. Without this the card reads "no data
              yet" in a deployment that can never produce data, and an
              operator waits instead of changing a setting. Rendered above the
              rows too, not only on the empty case: verdicts that cannot count
              still create rows, so a filled card can be just as stuck. */}
          {/* Which agents run once a day. Empty is the default and must be
              VISIBLE rather than assumed - an operator who turned the runner on
              in .env and mistyped a name sees the same empty page as one who
              never turned it on. A delegation wakes an agent without this
              list, so the text must not say that nothing runs. */}
          {/* `?.` on a field this page does not own: a status payload without
              it renders nothing here rather than throwing, and a throw takes
              the authority matrix and the whole page down with it - one card
              must never cost the page (same rule as the spend card). */}
          {status?.runner_agents ? (
            <p className="mb-2 text-xs text-ink-3">
              {status.runner_agents.length === 0 ? (
                <>
                  No agent has a daily run. A delegated task still queues one
                  unattended turn for its agent. Whoever runs the server can set
                  SKEIN_AGENT_RUNNER to name the agents that also run once a day.
                </>
              ) : (
                <>
                  These agents run unattended once a day:{" "}
                  {status.runner_agents.join(", ")}.
                  {status.runner_daily_tokens
                    ? ` Each stops after ${status.runner_daily_tokens.toLocaleString()} tokens a day.`
                    : " No daily token ceiling is set."}
                </>
              )}
            </p>
          ) : null}
          {status?.trust_blocked ? (
            <p className="mb-2 text-xs text-weld">{status.trust_blocked}</p>
          ) : null}
          {errors.trust ? (
            failed("trust")
          ) : trust === null ? (
            <p className="text-sm text-ink-3">Loading…</p>
          ) : trust.length === 0 ? (
            <p className="text-sm text-ink-3">
              No reviewed proposals yet - trust is earned in Inbox → Approvals.
            </p>
          ) : (
            <ul className="space-y-2 text-sm">
              {trust.map((t) => (
                <li key={`${t.agent}-${t.entity}`}>
                  <span className="font-medium">{t.agent}</span> on {t.entity}:{" "}
                  {/* routine verdicts build no streak (docs/intent/routines.md
                      D11), so a row with only those has no streak to state,
                      and "no verified verdicts" would deny strong ones */}
                  {t.proposed === 0 && (t.routine_approved ?? 0) + (t.routine_rejected ?? 0) > 0
                    ? "no verdicts outside routines"
                    : `${t.approved}/${t.proposed} approved in settled history (${Math.round(t.approval_rate * 100)}%) · ${
                        t.recent_streak > 0
                          ? `${t.recent_streak} verified approval${t.recent_streak === 1 ? "" : "s"} in a row`
                          : t.last_verified_verdict === "rejected"
                            ? "last verified verdict was a rejection"
                            : (t.routine_approved ?? 0) + (t.routine_rejected ?? 0) > 0
                              ? "no verified verdicts outside routines"
                              : "no verified verdicts"
                      }`}
                  {(t.routine_approved ?? 0) + (t.routine_rejected ?? 0) > 0 ? (
                    <span className="ml-1 text-xs text-ink-3">
                      · routines, counted separately: {t.routine_approved ?? 0} approved,{" "}
                      {t.routine_rejected ?? 0} rejected
                    </span>
                  ) : null}
                  {/* The level the streak is measured FROM. Without it the
                      promotion hint below names a destination with no origin,
                      and a reader cannot tell an agent one approval away from
                      its first grant from one already acting alone. Same
                      helper as the authority card, so a gate-off deployment
                      gets the same honest wording in both places. */}
                  <span className="ml-1 text-xs text-ink-3">
                    · today:{" "}
                    {levelLabel(
                      t.effective_level ?? t.current_level,
                      gateOn,
                      alwaysReview.includes(t.entity),
                      t.review_expired,
                    )}
                  </span>
                  {/* text-ok, not a raw palette green: scripts/check_theme_contrast.py
                    sweeps the tokens parsed out of globals.css and theme.ts, so a
                    hardcoded hex is the one color here proved against no pack */}
                  {t.suggestion && (
                    <p className="text-xs font-medium text-ok">
                      💡 {t.suggestion}
                    </p>
                  )}
                </li>
              ))}
            </ul>
          )}
        </Card>

        {manage && (
          <Card title="Season readout - the trust loop">
            {/* the posture note's exit trigger calls the season-end decision
                "a read, not a debate" (docs/ROADMAP.md). This card is that
                read - zeros included, because zeros ARE the trigger. */}
            {errors.season ? (
              failed("season")
            ) : season === null ? (
              <p className="text-sm text-ink-3">Loading…</p>
            ) : (
              <div className="space-y-2 text-sm">
                <p className="text-xs text-ink-3">
                  {season.season} · {season.days_left} day
                  {season.days_left === 1 ? "" : "s"} left. At season end this
                  card decides whether the agent surface grows or narrows.
                </p>
                <p>
                  <span className="tabular-nums">{season.verdicts.settled}</span>{" "}
                  verdict{season.verdicts.settled === 1 ? "" : "s"} settled - {" "}
                  {season.verdicts.approved} approved ·{" "}
                  {season.verdicts.rejected} rejected ·{" "}
                  <span
                    className={
                      season.verdicts.settled > 0 && season.verdicts.strong === 0
                        ? "font-medium text-danger"
                        : ""
                    }
                  >
                    {season.verdicts.strong} with strong identity
                  </span>
                </p>
                <p>
                  {season.proposals} proposal
                  {season.proposals === 1 ? "" : "s"} filed ·{" "}
                  {season.delegations.started} delegation
                  {season.delegations.started === 1 ? "" : "s"} started ·{" "}
                  {season.delegations.accepted} accepted ·{" "}
                  {season.authority_changes.length} authority change
                  {season.authority_changes.length === 1 ? "" : "s"}
                </p>
                {season.routine &&
                (season.routine.verdicts.settled > 0 || season.routine.delegations.started > 0) ? (
                  <p className="text-ink-2">
                    From routines, counted separately:{" "}
                    {plural(season.routine.verdicts.settled, "acceptance verdict")} (
                    {season.routine.verdicts.approved} approved · {season.routine.verdicts.rejected}{" "}
                    rejected) · {plural(season.routine.delegations.started, "delegation")} started ·{" "}
                    {season.routine.delegations.accepted} accepted.
                  </p>
                ) : null}
                {season.by_agent.length > 0 && (
                  <ul className="space-y-1 text-xs text-ink-2">
                    {season.by_agent.map((a) => (
                      <li key={a.proposed_by}>
                        <span className="font-medium">{a.proposed_by}</span>:{" "}
                        {a.proposed} proposed · {a.approved} approved ·{" "}
                        {a.rejected} rejected · {a.pending} pending
                        {a.routine ? ` · ${a.routine} from routines` : ""}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
          </Card>
        )}
        </div>

        <Card
          title="Team memory - steers agent chats (personal ones only their owner's)"
          className={mode === "memory" ? "" : "hidden"}
        >
          <WeakIdentityNotice className="mb-2" />
          {errors.memories ? (
            failed("memories")
          ) : memories === null ? (
            <p className="text-sm text-ink-3">Loading…</p>
          ) : memories.length === 0 ? (
            <p id="memories-empty" tabIndex={-1} className="text-sm text-ink-3">
              Nothing remembered yet - /remember in chat adds one.
            </p>
          ) : (
            <ul className="space-y-1.5 text-sm">
              {memories.map((m) => (
                <li
                  key={m.id}
                  className="flex flex-wrap items-start justify-between gap-2"
                >
                  <span className="min-w-0">
                    {m.topic && (
                      <span className="mr-1.5 font-medium">[{m.topic}]</span>
                    )}
                    {m.content}
                    {/* recall returns the viewer's own and the team's, so
                        an addressed row is always the viewer's */}
                    {m.user && (
                      <span className="ml-1.5 text-xs text-ink-3">
                        (only you)
                      </span>
                    )}
                  </span>
                  {forgetting === m.id ? (
                    <span
                      onKeyDown={(e) => {
                        if (e.key !== "Escape") return;
                        setForgetting(null);
                        setTimeout(
                          () =>
                            document
                              .getElementById(`forget-memory-${m.id}`)
                              ?.focus(),
                          0,
                        );
                      }}
                      className="flex max-w-sm shrink-0 flex-col items-end gap-1 text-right text-xs"
                    >
                      <span id={`forget-memory-${m.id}-consequence`}>
                        Forget this memory? It will stop steering agent chats
                        and leave search. The activity record can retain up to
                        200 characters, and backups can retain the memory.
                      </span>
                      <span className="flex items-center gap-1">
                        <button
                          id={`confirm-forget-memory-${m.id}`}
                          autoFocus
                          aria-describedby={`forget-memory-${m.id}-consequence`}
                          onClick={async () => {
                            try {
                              await api(`/api/memories/${m.id}`, {
                                method: "DELETE",
                              });
                              // the row and its focused button unmount: the
                              // row that takes its place gets focus, or the
                              // empty-list line when none is left
                              const rows = memories ?? [];
                              const at = rows.findIndex((x) => x.id === m.id);
                              const next = rows[at + 1] ?? rows[at - 1];
                              setMemories((ms) =>
                                (ms ?? []).filter((x) => x.id !== m.id),
                              );
                              setForgetting(null);
                              reportStatus(
                                `Memory forgotten: ${m.topic || m.content.slice(0, 40)}.`,
                                "confirmation",
                              );
                              setTimeout(
                                () =>
                                  document
                                    .getElementById(
                                      next ? `forget-memory-${next.id}` : "memories-empty",
                                    )
                                    ?.focus(),
                                0,
                              );
                            } catch (e) {
                              reportStatus(actionError(e));
                              setTimeout(
                                () =>
                                  document
                                    .getElementById(`confirm-forget-memory-${m.id}`)
                                    ?.focus(),
                                0,
                              );
                            }
                          }}
                          className="rounded bg-danger-solid px-2 py-0.5 font-medium text-white hover:opacity-90"
                        >
                          Forget memory
                        </button>
                        <button
                          onClick={() => {
                            setForgetting(null);
                            setTimeout(
                              () =>
                                document
                                  .getElementById(`forget-memory-${m.id}`)
                                  ?.focus(),
                              0,
                            );
                          }}
                          className="text-ink-3 hover:text-ink"
                        >
                          Cancel forgetting
                        </button>
                      </span>
                    </span>
                  ) : (
                    <span className="flex shrink-0 gap-1">
                      {/* the route is StrongUser: the proposal quotes the
                          memory to the whole team */}
                      {m.user && identity?.strong && sharedMemories.includes(m.id) ? (
                        <span
                          id={`shared-memory-${m.id}`}
                          tabIndex={-1}
                          className="self-center text-xs text-ink-3"
                        >
                          waiting for a teammate
                        </span>
                      ) : m.user && identity?.strong ? (
                        <button
                          aria-disabled={sharingMemory === m.id}
                          onClick={async () => {
                            if (sharingMemory !== null) return;
                            setSharingMemory(m.id);
                            try {
                              const p = await api<{ id: number }>(
                                `/api/memories/${m.id}/share`,
                                { method: "POST" },
                              );
                              setSharedMemories((ids) => [...ids, m.id]);
                              setTimeout(
                                () => document.getElementById(`shared-memory-${m.id}`)?.focus(),
                                0,
                              );
                              reportStatus(
                                `Filed as proposal #${p.id}. Your teammates can read it in Inbox → Approvals, and another teammate approves it before it steers the agent for everyone.`,
                                "confirmation",
                              );
                            } catch (e) {
                              reportStatus(actionError(e));
                            } finally {
                              setSharingMemory(null);
                            }
                          }}
                          aria-label={`Share memory with the team: ${m.topic || m.content.slice(0, 40)}`}
                          className="rounded bg-raised px-2 py-0.5 text-xs text-ink-2 hover:bg-line aria-disabled:opacity-40"
                        >
                          share with the team
                        </button>
                      ) : null}
                      <button
                        id={`forget-memory-${m.id}`}
                        onClick={() => setForgetting(m.id)}
                        aria-label={`Forget memory: ${m.topic || m.content.slice(0, 40)}`}
                        className="rounded bg-raised px-2 py-0.5 text-xs text-ink-2 hover:bg-line"
                      >
                        forget…
                      </button>
                    </span>
                  )}
                </li>
              ))}
            </ul>
          )}
        </Card>

        {/* LAST on the page, and full width: a diagram is 560-820 units
            wide and never scales its labels down, so a half-width column
            makes even a 3-member turn scroll. A full-width card mid-grid
            also strands its neighbour alone in the left column. */}
        <Card
          title="Flocks - the last turns, as they ran"
          className={mode === "flocks" ? "md:col-span-2" : "hidden"}
        >
          {/* the installed flocks as DOORS, like the bench cards above: a
              chip opens chat with `/flock <slug> ` already in the composer
              (components/thread.tsx reads ?compose=). The card described the
              command and offered nowhere to run it. */}
          {flockRoster.length > 0 && (
            <ul className="mb-3 flex flex-wrap gap-2">
              {flockRoster.map((f) => (
                <li key={f.slug}>
                  <Link
                    href={`/chat?compose=${encodeURIComponent(`/flock ${f.slug} `)}`}
                    title={f.description}
                    className="flex items-center gap-1.5 rounded-full border border-line-strong px-2.5 py-1 text-xs transition-colors hover:border-thread-solid hover:bg-thread/5"
                  >
                    <span className="font-medium">{f.slug}</span>
                    <span className="text-ink-3">Ask group</span>
                    <span className="sr-only">
                      - open chat with /flock {f.slug} ready to send
                    </span>
                  </Link>
                </li>
              ))}
            </ul>
          )}
          <WeakIdentityNotice className="mb-2" />
          {traces === null ? (
            errors.traces ? (
              failed("traces")
            ) : (
              <p className="text-sm text-ink-3">Loading…</p>
            )
          ) : traces.length === 0 ? (
            <p className="text-sm text-ink-3">
              No flock has flown yet. Pick one above, or use{" "}
              <code className="text-xs">
                /flock &lt;flock&gt; &lt;message&gt;
              </code>{" "}
              in chat.
            </p>
          ) : (
            /* the LIST scrolls, not the page: five turns of diagram is more
               than a viewport, and this card is a look-back, not the page's
               subject. tabIndex makes the box scrollable by keyboard - it
               holds no focusable child, and an engine that does not focus
               scrollers on its own leaves the older turns unreachable. */
            <ul
              className="max-h-[36rem] space-y-6 overflow-y-auto pr-1 focus-visible:outline focus-visible:outline-2 focus-visible:outline-thread-solid"
              tabIndex={0}
              aria-label="Flock turns, newest first"
            >
              {traces.map((t) => (
                <li key={t.id}>
                  <div className="mb-1 flex flex-wrap items-baseline justify-between gap-2">
                    <span className="text-sm font-medium text-ink">
                      {t.flock}
                    </span>
                    <span className="text-xs text-ink-3">
                      {t.user} · {timeAgo(t.created_at)}
                    </span>
                  </div>
                  {/* the diagram scrolls inside its own box: the page body must
                    never scroll sideways on a phone. tabIndex makes that box
                    reachable - it holds nothing focusable, and an engine that
                    does not focus scrollers on its own (Safari) leaves a
                    keyboard-only reader unable to reach the right-hand
                    members at all. */}
                  <div
                    data-ring="inset"
                    className="overflow-x-auto rounded"
                    tabIndex={0}
                    role="group"
                    /* not "scrollable": whether it scrolls depends on the
                     viewport, and a label that claims it on a wide screen
                     describes something the reader cannot find */
                    aria-label={`${t.flock} flock diagram`}
                  >
                    <FlockDiamond trace={t} />
                  </div>
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>
    </main>
  );
}
