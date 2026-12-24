"use client";

import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";

import { useCrewName, VisibilityPicker } from "@/components/visibility-picker";
import {
  isTierChoice,
  ONLY_YOU,
  ROSTER,
  useRememberedAudience,
  useStrongIdentity,
} from "@/lib/audience";
import { actionError, api, getUser, isUnreachable, subscribeUser } from "@/lib/api";
import { notifyAttentionChange } from "@/lib/attention";
import { opensCapture } from "@/lib/capture-key";
import { isGated, subscribeGated } from "@/lib/gated";

// mirrors backend/app/services/capture.py PATTERNS, character for character
// (backend/tests/test_frontend_mirrors.py) - the preview must tell the truth
// about where a line will land, so the grammar is afforded, not memorized
const RULES: [string, RegExp][] = [
  ["question", /^\s*(q:|question:)/i],
  ["blocker", /^\s*(blocked|blocker|stuck)\b[:\s]/i],
  ["decision", /^\s*(decision:|decided\b)/i],
  ["promise", /^\s*(promised?:|commitment:)/i],
  // BEFORE the `waiting on` blocker heuristic below, which would otherwise
  // claim the same sentence. Without this rule the preview says "note" while
  // the backend (services/capture.py) files a received promise.
  // `waiting for:` and `waiting on` are one phrase to a reader and opposite
  // entities to the parser, so only the COLON form routes here - the bare
  // `waiting on` heuristic below still means blocker, and docs/LEXICON.md
  // settles the colon form as a promise
  ["awaiting", /^\s*(awaiting:|waiting for:)/i],
  ["request", /^\s*(req:|request:)/i],
  ["task", /^\s*(todo:|task:)/i],
  ["note", /^\s*(note:|fyi:|til:)/i],
  ["question", /\?\s*$/],
  ["blocker", /\b(blocked (by|on)|waiting on)\b/i],
  ["decision", /\bwe (decided|chose|are going with)\b/i],
  ["promise", /\bwe (promised|committed to)\b/i],
  ["task", /^\s*(fix|add|update|implement|write|ship|review|schedule)\b/i],
];

// `commitment:` in the regexes above is an INPUT alias only (typed muscle
// memory keeps working); the kind on the wire and on screen is promise
// (docs/LEXICON.md row 1). capture.py PREFIX plus `fb`, which the backend
// parses before PREFIX is read (backend/tests/test_frontend_mirrors.py).
const KNOWN_PREFIX =
  /^\s*(q|question|todo|task|note|fyi|til|decision|blocker|blocked|stuck|promised?|commitment|awaiting|waiting for|req|request|fb):\s*/i;

function readyToCapture(text: string): boolean {
  if (!text.trim() || /^\s*blocked on\s*$/i.test(text)) return false;
  // Python and JavaScript do not agree on each blank character. A line that
  // only the preview refuses is private text that the server can file for the team.
  if (previewKind(text).startsWith("⚠")) return false;
  const prefix = KNOWN_PREFIX.exec(text);
  return prefix === null || Boolean(text.slice(prefix[0].length).trim());
}

// services/private_notes.py FB_GUARD (backend/tests/test_frontend_mirrors.py).
const FB_GUARD = /^\s*(?:\S+\s+){0,4}(?:\S*[^\sA-Za-z0-9_])?[Ff][Bb]:/;

function previewKind(text: string): string {
  const lines = text.split("\n");
  // backend hard-rejects fb: buried in multi-line text - the preview must
  // say so, not claim "task" and then 400
  if (lines.some((l) => FB_GUARD.test(l))) {
    if (lines.filter((l) => l.trim()).length > 1)
      return "⚠ will not file - fb: must be captured alone";
    return /^\s*fb:/i.test(text)
      ? "private feedback"
      : "⚠ will not file - start the line with fb:";
  }
  for (const [kind, re] of RULES) if (re.test(text)) return kind;
  return "note";
}

// The kinds whose text the server reads further: a due date, or a teammate's
// name. No other draft leaves the browser before the person files it.
const PREVIEWED = ["question", "task", "promise", "awaiting"];

/** POST /api/capture/preview (routes/api.py). The date needs the team clock
 *  and the name needs the roster, so the browser does not parse them again.
 *  null: this kind takes no date. "": it takes one, and the draft names none. */
type Preview = { due_date?: string | null; refusal?: string };

const dueText = (due?: string | null) =>
  due == null ? "" : due ? ` · due ${due}` : " · no due date";

const CHIPS: { prefix: string; label: string }[] = [
  { prefix: "todo:", label: "task" },
  { prefix: "q:", label: "question" },
  { prefix: "blocked on", label: "blocker" },
  { prefix: "decision:", label: "decision" },
  { prefix: "promised:", label: "promise" },
  { prefix: "awaiting:", label: "awaiting" },
  { prefix: "req:", label: "request" },
  { prefix: "note:", label: "note" },
  { prefix: "fb:", label: "private feedback" },
];

export function CapturePalette() {
  const [open, setOpen] = useState(false);
  const gated = useSyncExternalStore(subscribeGated, isGated, () => false);
  // nav.tsx renders the search box only for a named visitor, and `gated` is a
  // DIFFERENT condition (the auth gate standing in for the page) - so an
  // anonymous visitor reaches this dialog with no search box in the nav. The
  // footer must not send them to a control that is not on their screen.
  const user = useSyncExternalStore(subscribeUser, getUser, () => "anonymous");
  const canSearch = user !== "anonymous";
  const [text, setText] = useState("");
  const [generatedDraft, setGeneratedDraft] = useState("");
  const [result, setResult] = useState<string | null>(null);
  const strong = useStrongIdentity();
  // no private default or remembered "only you" for a weak identity
  // (lib/audience.ts::useStrongIdentity)
  const [remembered, setRemembered] = useRememberedAudience(
    "capture",
    strong ? ONLY_YOU : ROSTER,
    (v) => isTierChoice(v) && (strong || (v as { visibility: string }).visibility !== "private"),
  );
  const kind = text.trim() ? previewKind(text) : "";
  // One press shares one question or request. It is not the remembered choice:
  // that would start the next private note at the roster.
  const [shared, setShared] = useState(false);
  if (shared && !text) setShared(false);
  const forOthers = kind === "question" || kind === "request";
  const tier = forOthers && shared ? ROSTER : remembered;
  const unseen = forOthers && tier.visibility === "private";
  const crewName = useCrewName(tier.visibility === "crew" ? tier.crew_id : undefined);
  const [previewed, setPreviewed] = useState<(Preview & { body: string }) | null>(null);
  const body = JSON.stringify({ text, ...tier });
  // An answer about an older draft says nothing about this one.
  const read = previewed?.body === body ? previewed : null;
  const ready = readyToCapture(text) && !read?.refusal;
  const asks = open && !gated && PREVIEWED.includes(kind) && readyToCapture(text);
  useEffect(() => {
    if (!asks) return;
    let live = true;
    const timer = setTimeout(() => {
      api<Preview>("/api/capture/preview", { method: "POST", body })
        .then((answer) => {
          if (live) setPreviewed({ ...answer, body });
        })
        // With no answer, the line names the kind and claims nothing more.
        .catch(() => {});
    }, 250);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [asks, body]);
  const [busy, setBusy] = useState(false);
  const closeTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  const placeCaretRef = useRef(false);
  const generatedDraftRef = useRef("");
  // mirrors `text` for the once-mounted window listener below, which would
  // otherwise read the first render's empty string forever
  const textRef = useRef("");
  useEffect(() => {
    textRef.current = text;
  }, [text]);
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const receiptRef = useRef<{
    kind: string;
    id: number;
    firstWatchGeneration?: number;
  } | null>(null);
  const firstWatchGenerationRef = useRef<number | undefined>(undefined);

  useEffect(() => {
    // ⌘K belongs to search (components/nav-search.tsx), which is where every
    // other product puts it. Capture opens on a bare C instead, which a person
    // can turn off (lib/capture-key.ts). It goes through the same event as the
    // nav button, because the nav drawer and search close on that event.
    // Escape still belongs to this dialog while it is open.
    const onKey = (e: KeyboardEvent) => {
      if (opensCapture(e)) {
        e.preventDefault();
        window.dispatchEvent(new Event("skein-capture-open"));
        return;
      }
      if (e.key === "Escape") {
        // A generated First Watch prefix is not a person's draft. It closes in
        // one gesture; text they added keeps the existing clear-then-close rule.
        const generated = textRef.current === generatedDraftRef.current;
        if (textRef.current.trim() && !generated) {
          generatedDraftRef.current = "";
          setGeneratedDraft("");
          setText("");
        } else {
          generatedDraftRef.current = "";
          setGeneratedDraft("");
          setText("");
          setOpen(false);
        }
      }
    };
    // the nav's Capture button, the C key above, My Day, and First Watch
    // dispatch this
    const onOpen = (event: Event) => {
      if (closeTimer.current) clearTimeout(closeTimer.current);
      openerRef.current = document.activeElement as HTMLElement | null;
      const detail = (
        event as CustomEvent<{ text?: string; firstWatchGeneration?: number }>
      ).detail;
      const initial = detail?.text;
      firstWatchGenerationRef.current = detail?.firstWatchGeneration;
      generatedDraftRef.current = "";
          setGeneratedDraft("");
      if (!textRef.current && initial) {
        generatedDraftRef.current = initial;
        setGeneratedDraft(initial);
        placeCaretRef.current = true;
        setText(initial);
      }
      setResult(null);
      setOpen(true);
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("skein-capture-open", onOpen);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("skein-capture-open", onOpen);
      if (closeTimer.current) clearTimeout(closeTimer.current);
    };
  }, []);

  // dialog contract: focus returns to whatever opened the palette
  useEffect(() => {
    if (open) return;
    // A popup that closes when capture opens (page help, the You menu, the
    // mobile chat list) takes its focused element with it, and focus() on a
    // detached or hidden node leaves the reader on <body>.
    const opener = openerRef.current;
    if (opener?.isConnected && opener.checkVisibility?.() !== false) opener.focus();
    else if (opener) document.getElementById("content")?.focus();
    const receipt = receiptRef.current;
    if (!receipt) return;
    receiptRef.current = null;
    firstWatchGenerationRef.current = undefined;
    window.dispatchEvent(new CustomEvent("skein-capture-complete", { detail: receipt }));
  }, [open]);

  useEffect(() => {
    if (!open || !placeCaretRef.current || !inputRef.current) return;
    placeCaretRef.current = false;
    inputRef.current.focus();
    inputRef.current.setSelectionRange(text.length, text.length);
  }, [open, text]);

  useEffect(() => {
    if (!open || gated) return;
    // the status nodes stay live (status-region.tsx)
    const changed = [...document.body.children].filter(
      (element) =>
        !element.contains(dialogRef.current) &&
        !element.hasAttribute("inert") &&
        !element.hasAttribute("data-status-region"),
    ) as HTMLElement[];
    changed.forEach((element) => element.setAttribute("inert", ""));
    return () => changed.forEach((element) => element.removeAttribute("inert"));
  }, [gated, open]);

  const trapTab = (e: React.KeyboardEvent) => {
    if (e.key !== "Tab" || !dialogRef.current) return;
    // `select` and `input` are in this list because the visibility picker is
    // a select and mounts BELOW the Capture button. Without them the last
    // focusable is Capture, Tab from it wraps to the first chip, and the one
    // control that decides who can read the capture is unreachable by
    // keyboard. Anything focusable in this dialog must match this selector,
    // or Tab skips it the same way.
    const focusables = dialogRef.current.querySelectorAll<HTMLElement>(
      "button:not([disabled]), textarea, select, input:not([type=hidden]), a[href], [tabindex]",
    );
    if (focusables.length === 0) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  };

  const submit = useCallback(async () => {
    if (!ready || busy) return;
    setBusy(true);
    try {
      const r = await api<{
        kind: string;
        id: number;
        due_date?: string;
        visibility?: string;
      }>("/api/capture", { method: "POST", body });
      notifyAttentionChange();
      receiptRef.current = {
        ...r,
        ...(firstWatchGenerationRef.current === undefined
          ? {}
          : { firstWatchGeneration: firstWatchGenerationRef.current }),
      };
      const audience = {
        private: "only you",
        crew: crewName ? `${crewName} only` : "one crew only",
        workspace: "everyone on the roster",
      }[r.visibility ?? ""];
      setResult(
        `Captured as ${r.kind} #${r.id}${dueText(r.due_date)}` +
          (audience ? ` · visible to ${audience}` : ""),
      );
      generatedDraftRef.current = "";
          setGeneratedDraft("");
      setText("");
      // the tier is remembered (lib/audience.ts), not reset: the picker in
      // this dialog shows it each time the dialog opens, and a person who
      // shares every capture does not pick the roster each time
      // long enough to read the date and the audience, and for the live
      // region to announce them, before the dialog goes
      closeTimer.current = setTimeout(() => setOpen(false), 2500);
    } catch (err) {
      const recovery = isUnreachable(err)
        ? " Search for the record before you try again."
        : "";
      setResult(`⚠️ ${actionError(err)}${recovery}`);
    } finally {
      setBusy(false);
    }
  }, [ready, busy, body, crewName]);

  // An edit starts the next capture. A result left standing hides the
  // "will file as" preview under an old failure, and the success auto-close
  // shuts the dialog on the text the reader is typing.
  const startEdit = () => {
    setResult(null);
    if (closeTimer.current) clearTimeout(closeTimer.current);
    closeTimer.current = null;
  };

  const applyChip = (prefix: string) => {
    startEdit();
    setText((t) => `${prefix} ${t.replace(KNOWN_PREFIX, "").trimStart()}`);
    inputRef.current?.focus();
  };

  // the gate out-ranks nothing on z-index (this is z-50, the gate z-30), so
  // without this the Capture button opened a box over the gate that could
  // only ever answer 401
  if (!open || gated) return null;
  const hasRealDraft = Boolean(
    text.trim() && text !== generatedDraft,
  );
  const closeOrClear = () => {
    if (hasRealDraft) {
      generatedDraftRef.current = "";
          setGeneratedDraft("");
      setText("");
      return;
    }
    generatedDraftRef.current = "";
          setGeneratedDraft("");
    setText("");
    setOpen(false);
  };
  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto overscroll-contain bg-black/30 px-4 py-4 sm:pt-32"
      onClick={() => {
        // most of a phone screen is backdrop - never discard text the person added
        if (!text.trim() || text === generatedDraftRef.current) {
          generatedDraftRef.current = "";
          setGeneratedDraft("");
          setText("");
          setOpen(false);
        }
      }}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label="Quick capture"
        className="w-full max-w-lg rounded-xl border border-line-strong bg-card p-4 shadow-float"
        onClick={(e) => e.stopPropagation()}
        onKeyDown={trapTab}
      >
        <div className="mb-2 flex items-center justify-between gap-2">
          <p className="font-mono text-[11px] font-medium uppercase tracking-[0.12em] text-ink-3">
            Quick capture
          </p>
          <button
            type="button"
            onClick={closeOrClear}
            className="min-h-6 rounded px-2 py-1 text-xs text-ink-2 hover:bg-raised hover:text-ink"
          >
            {hasRealDraft ? "Clear draft" : "Close"}
          </button>
        </div>
        <div className="mb-2 flex flex-wrap gap-1">
          {CHIPS.map((c) => (
            <button
              key={c.prefix}
              onClick={() => applyChip(c.prefix)}
              title={`Start with "${c.prefix}"`}
              className="rounded-full bg-raised px-2.5 py-1.5 text-[11px] text-ink-2 hover:bg-line hover:text-ink md:px-2 md:py-0.5"
            >
              {c.label}
            </button>
          ))}
        </div>
        <label htmlFor="capture-text" className="mb-1 block text-xs text-ink-3">
          What to capture
        </label>
        <textarea
          id="capture-text"
          autoFocus
          ref={inputRef}
          name="capture-text"
          aria-label="What to capture"
          rows={3}
          value={text}
          onChange={(e) => {
            startEdit();
            setText(e.target.value);
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              submit();
            }
          }}
          placeholder="todo: ship the API · why is staging down? · blocked on vendor…"
          className="w-full resize-none rounded-lg border border-line-strong bg-transparent p-2 text-sm outline-none focus:border-thread-solid"
        />
        <div className="mt-2 flex items-center justify-between gap-2">
          <span
            role={result?.startsWith("⚠️") ? "alert" : "status"}
            aria-live="polite"
            className="text-xs text-ink-3"
          >
            {result ??
              (kind
                ? kind.startsWith("⚠")
                  ? kind
                  : read?.refusal
                    ? `⚠ will not file - ${read.refusal}`
                    : `will file as: ${kind}${dueText(read?.due_date)}` +
                      (unseen
                        ? ` · only you can see it, so nobody else can ${kind === "question" ? "answer" : "triage"} it`
                        : "") +
                      (kind === "private feedback" ? " (requires strong identity)" : "")
                : [
                    <span
                      key="kbd"
                      className="[@media(any-pointer:coarse)]:hidden"
                    >
                      Enter to save · Esc to close
                    </span>,
                    <span
                      key="touch"
                      className="[@media(any-pointer:fine)]:hidden"
                    >
                      Capture to save · tap outside to close
                    </span>,
                  ])}
          </span>
          <button
            onClick={submit}
            disabled={busy || !ready}
            className="rounded-lg bg-thread-solid px-3 py-1.5 text-sm font-medium text-white hover:opacity-90 disabled:opacity-40"
          >
            Capture
          </button>
        </div>
        {unseen && (
          <button
            type="button"
            onClick={() => {
              startEdit();
              setShared(true);
              // this button goes with the audience it changes
              inputRef.current?.focus();
            }}
            className="mt-1 min-h-6 text-xs font-medium text-thread underline"
          >
            Make it visible to everyone on the roster
          </button>
        )}
        <div className="mt-2">
          {/* An `fb:` capture short-circuits in services/capture.py BEFORE the
              tier is read, into the private schema - one no other code
              path opens. The tier IS still on the wire - submit sends the
              whole state - and the server discards it, so a picker reading
              "Platform only" would state a choice that has no effect. It
              fails safe (more private, not less), which is exactly why it
              would never be noticed. */}
          {previewKind(text) === "private feedback" ? (
            <p className="text-xs text-ink-3">
              Visible to <span className="text-ink-2">only you</span> - feedback
              is kept out of the shared record, so it takes no other choice.
            </p>
          ) : (
            <VisibilityPicker
          value={tier}
          onChange={(next) => {
            setShared(false);
            setRemembered(next);
          }}
          label="capture"
          allowPrivate={strong}
        />
          )}
        </div>
        <div className="mt-3 border-t border-line pt-2 text-[11px] leading-relaxed text-ink-3">
          Tap a chip or type a prefix - the line above the button always shows
          where your text will land. No prefix files a note. <code>req:</code>{" "}
          files a request for triage. <code>fb: name - …</code> stays private to you.
          {/* The read/write split is the reported confusion: this dialog and
              the nav search box look alike and do opposite things. Naming the
              other door here is what keeps a search from being typed into the
              one input that FILES what it is given. */}
          {canSearch ? (
            <>
              {" "}
              Quick capture writes new records only. To find a record that
              exists, use the search box in the top bar.
            </>
          ) : null}
        </div>
      </div>
    </div>
  );
}
