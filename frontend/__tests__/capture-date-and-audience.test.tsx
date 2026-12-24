import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

/** The line above the Capture button states what the server reads in the
 *  draft, and who can see the record. A date that Skein missed, or a question
 *  that nobody can answer, shows here or nowhere. */

type Body = { text: string; visibility: string; crew_id: number };
const sent: { url: string; body: Body }[] = [];
let answer: (url: string, body: Body) => unknown = () => ({});

vi.mock("@/lib/api", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...real,
    api: async (url: string, init?: RequestInit) => {
      if (url.startsWith("/api/crews")) return [];
      const body = JSON.parse(String(init?.body)) as Body;
      sent.push({ url, body });
      return answer(url, body);
    },
  };
});
vi.mock("@/lib/auth", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/lib/auth")>();
  return { ...real, sessionSnapshot: () => ({ ...real.sessionSnapshot(), strong: true }) };
});

import { CapturePalette } from "@/components/capture-palette";

const PREVIEW = "/api/capture/preview";
const type = (text: string) =>
  fireEvent.change(screen.getByLabelText("What to capture"), { target: { value: text } });
const captureButton = () => screen.getByRole("button", { name: "Capture" }) as HTMLButtonElement;
const audience = () =>
  (screen.getByLabelText("Who can see this capture") as HTMLSelectElement).value;
const share = () =>
  screen.queryByRole("button", { name: "Make it visible to everyone on the roster" });

beforeEach(async () => {
  sent.length = 0;
  answer = () => ({ due_date: "", refusal: "" });
  localStorage.clear();
  render(<CapturePalette />);
  act(() => {
    window.dispatchEvent(new Event("skein-capture-open"));
  });
  await screen.findByLabelText("Who can see this capture");
});

describe("the due date in quick capture", () => {
  it("shows the date that the server read, or that it read none", async () => {
    answer = (_url, body) => ({
      due_date: body.text.endsWith("Friday") ? "2026-12-25" : "",
      refusal: "",
    });
    type("todo: renew the cert by Friday");
    expect(await screen.findByText("will file as: task · due 2026-12-25")).toBeTruthy();
    type("todo: renew the cert by next Friday noon");
    // the old draft's date must not stand beside the new text
    expect(screen.getByText("will file as: task")).toBeTruthy();
    expect(await screen.findByText("will file as: task · no due date")).toBeTruthy();
  });

  it("claims nothing about a date when the server does not answer", async () => {
    answer = () => {
      throw new Error("backend unreachable");
    };
    type("todo: renew the cert");
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(screen.getByText("will file as: task")).toBeTruthy();
  });

  it("names the date and the audience in the receipt", async () => {
    answer = (url) =>
      url === PREVIEW
        ? { due_date: "2026-12-25", refusal: "" }
        : { kind: "task", id: 7, due_date: "2026-12-25", visibility: "private" };
    type("todo: renew the cert by Friday");
    fireEvent.click(captureButton());
    expect(
      await screen.findByText("Captured as task #7 · due 2026-12-25 · visible to only you"),
    ).toBeTruthy();
  });

  it("sends no private feedback, and no draft with nothing to read", async () => {
    for (const draft of ["fb: dana - clear feedback", "note: retro moved to Thursdays"]) {
      type(draft);
      // past the pause that sends a draft
      await act(() => new Promise((done) => setTimeout(done, 350)));
      expect(sent).toEqual([]);
    }
    type("todo: the last draft");
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body.text).toBe("todo: the last draft");
  });
});

describe("a question or a request that only you can see", () => {
  it.each([
    ["q: who owns the staging cert?", "question", "answer"],
    ["req: a dashboard for the board meeting", "request", "triage"],
  ])("says that nobody else can act on %s, and one press shares it", async (text, kind, verb) => {
    answer = () => ({ due_date: null, refusal: "" });
    type(text);
    expect(
      screen.getByText(
        `will file as: ${kind} · only you can see it, so nobody else can ${verb} it`,
      ),
    ).toBeTruthy();
    expect(audience()).toBe("private");

    fireEvent.click(share()!);
    expect(screen.getByText(`will file as: ${kind}`)).toBeTruthy();
    expect(audience()).toBe("workspace");
    expect(document.activeElement).toBe(screen.getByLabelText("What to capture"));

    answer = () => ({ kind, id: 3, visibility: "workspace" });
    fireEvent.click(captureButton());
    expect(
      await screen.findByText(`Captured as ${kind} #3 · visible to everyone on the roster`),
    ).toBeTruthy();
    expect(sent.at(-1)?.body.visibility).toBe("workspace");

    // one shared question must not move the start of the next record
    type("q: a second question?");
    expect(audience()).toBe("private");
  });

  it("keeps the press to a question: the same draft as a note is private again", () => {
    type("q: who owns the staging cert?");
    fireEvent.click(share()!);
    type("note: the staging cert is mine");
    expect(audience()).toBe("private");
    expect(share()).toBeNull();
  });

  it("does not offer a filing that the server refuses", async () => {
    const refusal =
      '"only you" means one reader, so this takes no assignee.' +
      " Pick a crew, or make it visible to everyone on the roster.";
    answer = (_url, body) => ({
      due_date: null,
      refusal: body.visibility === "private" ? refusal : "",
    });
    type("q: marcus - where do we log the staging errors?");
    expect(await screen.findByText(`⚠ will not file - ${refusal}`)).toBeTruthy();
    expect(captureButton().disabled).toBe(true);
    fireEvent.keyDown(screen.getByLabelText("What to capture"), { key: "Enter" });
    expect(sent.every((call) => call.url === PREVIEW)).toBe(true);

    fireEvent.click(share()!);
    expect(captureButton().disabled).toBe(false);
    expect(screen.getByText("will file as: question")).toBeTruthy();
  });
});
