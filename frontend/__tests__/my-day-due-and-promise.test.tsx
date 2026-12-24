import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

/** A dated row says its date, or that it is late. */

const mocks = vi.hoisted(() => ({ api: vi.fn() }));

const task = (id: number, title: string, due_date: string | null) => ({
  id,
  title,
  due_date,
  status: "todo",
  assignee: "tester",
  priority: "medium",
  committed_week: null,
});
const late = task(1, "Renew the cert", "2026-12-10");
const soon = task(2, "Send the deck", "2026-12-24");
const briefing = {
  user: "tester",
  date: "2026-12-24",
  attention_total: 1,
  pending_reviews_total: 0,
  attention: [
    {
      kind: "promise",
      ref_id: 7,
      group: "commit",
      audience: "you",
      label: "promise #7: demo to client",
      reason: "due 2026-12-25",
      link: "/portfolio#promise-7",
    },
  ],
  your_work: {
    tasks: [late, soon, task(3, "Read the brief", null)],
    due_soon: [late, soon],
    standup_suggestion: "",
  },
  team: { recently_shipped: [], escalated_blockers: [], todays_events: [], recent_activity: [] },
};

vi.mock("@/lib/api", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/lib/api")>();
  return { ...real, api: mocks.api };
});
vi.mock("next/navigation", () => ({ usePathname: () => "/" }));

import MyDay from "@/app/page";

let settled = false;
beforeEach(() => {
  vi.clearAllMocks();
  settled = false;
  window.localStorage.setItem("skein-user", "tester");
  window.localStorage.setItem("skein-onboarded:tester", "1");
  mocks.api.mockImplementation((path: string, opts?: { method?: string }) => {
    if (opts?.method) {
      settled = true;
      return Promise.resolve({});
    }
    if (path === "/api/briefing")
      return Promise.resolve(settled ? { ...briefing, attention: [] } : briefing);
    if (path.startsWith("/api/field-guide/hint"))
      return Promise.resolve({ suggestion: null, tied_count: 0, total: 1 });
    if (path.startsWith("/api/delta"))
      return Promise.resolve({ since: "", quiet: true, items: [] });
    return Promise.resolve([]);
  });
});

const button = (name: RegExp) => screen.findByRole("button", { name });

describe("the due date on a My Day task", () => {
  it("shows the date, and says when it is past", async () => {
    render(<MyDay />);
    const row = (await button(/^done task #1:/)).closest("li")!;
    expect(row.textContent).toContain("due 2026-12-10 · overdue");
    const today = (await button(/^done task #2:/)).closest("li")!;
    expect(today.textContent).toContain("due 2026-12-24");
    expect(today.textContent).not.toContain("overdue");
    expect((await button(/^done task #3:/)).closest("li")!.textContent).not.toContain("due");
    const week = screen.getByText(/Due within a week/).textContent;
    expect(week).toContain("#1 Renew the cert (due 2026-12-10 · overdue)");
    expect(week).toContain("#2 Send the deck (due 2026-12-24)");
  });
});
