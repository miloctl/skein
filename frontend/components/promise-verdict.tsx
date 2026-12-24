"use client";

import { useRef, useState } from "react";

import { actionError, api } from "@/lib/api";
import { reportStatus } from "@/lib/status";

/** Records whether a promise was kept, on My Day and on Plan the week. Both
 *  verdicts are final (services/promises.py), and a slip on a phone must not
 *  record a miss, so "missed" takes a second press. */
export function PromiseVerdict({
  id,
  label,
  onDone,
}: {
  id: number;
  label: string;
  onDone: (control: HTMLElement | null) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const missed = useRef<HTMLButtonElement>(null);
  const settle = async (status: "kept" | "missed") => {
    if (busy) return;
    const control = document.activeElement as HTMLElement | null;
    setBusy(true);
    try {
      await api(`/api/promises/${id}/status`, {
        method: "POST",
        body: JSON.stringify({ status }),
      });
      reportStatus(`Promise #${id} marked ${status}.`, "confirmation");
      onDone(control);
    } catch (e) {
      reportStatus(actionError(e));
    } finally {
      setBusy(false);
    }
  };
  // aria-disabled, never disabled, for the reason components/document-editor.tsx gives
  const chip =
    "min-h-6 rounded bg-raised px-2 py-1.5 text-xs text-ink-2 hover:bg-line aria-disabled:opacity-50 md:py-0.5";
  // sr-only, not aria-label: the visible words must lead the accessible name,
  // or voice control cannot match them
  const name = <span className="sr-only">: {label}</span>;
  return confirming ? (
    // keyed: React reuses an unkeyed "mark missed…" node as the final button,
    // and a double press skips the question
    <span key="confirm" className="mt-0.5 flex flex-wrap items-center gap-1.5 text-xs">
      <span id={`promise-${id}-final`} className="text-ink-2">
        You cannot undo this.
      </span>
      <button
        type="button"
        aria-disabled={busy}
        aria-describedby={`promise-${id}-final`}
        onClick={() => settle("missed")}
        className={chip}
      >
        mark missed{name}
      </button>
      <button
        type="button"
        autoFocus
        onClick={() => {
          setConfirming(false);
          setTimeout(() => missed.current?.focus(), 0);
        }}
        className={chip}
      >
        cancel{name}
      </button>
    </span>
  ) : (
    <span key="verdicts" className="mt-0.5 flex flex-wrap gap-1.5">
      <button type="button" aria-disabled={busy} onClick={() => settle("kept")} className={chip}>
        mark kept{name}
      </button>
      <button type="button" ref={missed} onClick={() => setConfirming(true)} className={chip}>
        mark missed…{name}
      </button>
    </span>
  );
}
