import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

const trust = {
  last: "",
};

vi.mock("@/lib/api", async (importOriginal) => {
  const real = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...real,
    api: (path: string) => {
      if (path === "/api/agents")
        return Promise.resolve([
          {
            agent: "agent",
            identity_owner: "core",
            delegatable: true,
            open_tasks: 1,
            pending_proposals: 0,
            last_seen: null,
            authority: [],
          },
        ]);
      if (path === "/api/agents/agent/inbox")
        return Promise.resolve({
          agent: "agent",
          delegated_tasks: [
            {
              id: 25,
              title: "Review the findings",
              description: "Read the study and summarize the evidence.",
              status: "todo",
              priority: "high",
              sponsor: "marcus",
              due_date: "2026-08-31",
              milestone_id: 2,
              engagement_id: 3,
              awaiting_acceptance: false,
            },
            {
              id: 26,
              title: "Draft the runbook",
              description: "",
              status: "in_progress",
              priority: "medium",
              sponsor: "marcus",
              due_date: null,
              milestone_id: null,
              engagement_id: null,
              awaiting_acceptance: true,
            },
          ],
          open_questions: [],
          rejected_proposals: [],
          notifications: [],
        });
      if (path === "/api/agents/trust")
        return Promise.resolve([
          {
            agent: "agent",
            entity: "task",
            proposed: 1,
            approved: 1,
            rejected: 0,
            approval_rate: 1,
            recent_streak: 0,
            last_verified_verdict: trust.last,
            current_level: "review",
            suggestion: "",
          },
        ]);
      if (path === "/api/agents/entities")
        return Promise.resolve({ entities: [], always_review: [] });
      if (path === "/api/agents/status")
        return Promise.resolve({
          provider: "mock",
          model: "",
          provider_error: "",
          review_gate: true,
          trust_blocked: "",
          runner_agents: [],
          runner_daily_tokens: 0,
          context_strategy: "",
          context_error: "",
        });
      return Promise.resolve([]);
    },
  };
});
vi.mock("next/navigation", () => ({ usePathname: () => "/agents" }));

import AgentsPage from "@/app/agents/page";

describe("Mission control inbox", () => {
  it("opens beside Mission control, moves focus, and shows task context", async () => {
    render(<AgentsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Active work" }));
    const button = await screen.findByRole("button", { name: "Open inbox for agent" });
    fireEvent.click(button);

    const heading = await screen.findByRole("heading", { name: "Inbox - agent" });
    await waitFor(() => expect(document.activeElement).toBe(heading));
    expect(button.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByText(/Read the study and summarize the evidence/)).toBeTruthy();
    expect(screen.getByText(/Engagement #3/)).toBeTruthy();
    // one of the two is handed in, and "in_progress" alone reads as open work
    const waiting = screen.getAllByText(/waits for the sponsor's verdict/);
    expect(waiting).toHaveLength(1);
    expect(waiting[0].textContent).toContain("Draft the runbook");
  });

  it("does not deny the turn that a delegation starts", async () => {
    // the daily list is empty here, and a delegation wakes an agent without it
    render(<AgentsPage />);
    expect(await screen.findByText(/No agent has a daily run/)).toBeTruthy();
    expect(document.body.textContent).toContain("A delegated task still queues one unattended turn");
    expect(document.body.textContent).not.toContain("Nothing runs an agent unattended");
  });

  it("closes the selected inbox and does not carry it into another page view", async () => {
    render(<AgentsPage />);
    fireEvent.click(screen.getByRole("button", { name: "Active work" }));
    fireEvent.click(await screen.findByRole("button", { name: "Open inbox for agent" }));
    expect(await screen.findByRole("heading", { name: "Inbox - agent" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Close inbox for agent" }));
    expect(screen.queryByRole("heading", { name: "Inbox - agent" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Open inbox for agent" }));
    await screen.findByRole("heading", { name: "Inbox - agent" });
    fireEvent.click(screen.getByRole("button", { name: "Specialists" }));
    expect(screen.queryByRole("heading", { name: "Inbox - agent" })).toBeNull();
  });

  it("says that a verdict on a delegated task leads to no promotion", async () => {
    // services/delegation.py::NO_AUTHORITY holds task_completion
    render(<AgentsPage />);
    expect(
      await screen.findByText(/A verdict on a delegated task .* does not lead to a promotion/),
    ).toBeTruthy();
  });

  it("does not call an absent verified verdict a rejection", async () => {
    trust.last = "";
    render(<AgentsPage />);
    await screen.findByText(/1\/1 approved/);
    expect(document.body.textContent).not.toContain("last verdict was not an approval");
    expect(document.body.textContent).toContain("no verified verdicts");
  });
});
