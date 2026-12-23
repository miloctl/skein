"""First-run onboarding: a checklist computed from real state, not a wizard.
The team gives the tool one honest chance - the first ten minutes must land
someone in a workspace that describes THEIR work, not seed fiction."""

from .. import db

# (id, label, link, hint, scope). The link goes where the step happens, and the
# hint says how. ⌘K in a hint is a token that components/shortcut.tsx spells
# for the reader's keyboard. A link that starts with "#" runs an action on My
# Day (app/page.tsx::runStep), where a "/" link does nothing. Personal steps
# come before team steps.
STEPS = (
    (
        "pick_name",
        "Pick your name so work is attributed to you",
        "/settings",
        "Settings → Identity - the 👤 menu in the top bar takes you there.",
        "you",
    ),
    (
        "first_capture",
        "Capture something",
        "#capture",
        "Select Capture in the top bar - try 'todo: …', 'blocked on …', or 'decision: …'.",
        "you",
    ),
    (
        "first_standup",
        "Post a standup",
        "#standup",
        "Open the Standup card on My Day and write one line. Blockers in it are"
        " filed with an escalation clock.",
        "you",
    ),
    (
        "setup_key",
        "Set up a personal API key for the CLI",
        "/settings",
        "The CLI requires a personal API key. A personal key also opens private"
        " web surfaces when deployment sign-in is unavailable. Settings shows the"
        " command to create your first key.",
        "you",
    ),
    (
        "first_engagement",
        "Start the team's first engagement",
        "/intake",
        "Submit a request on Inbox → Requests, then accept it.",
        "team",
    ),
    (
        "invite_team",
        "Get a teammate in",
        "/settings",
        "Send them the URL. They pick a name in Settings.",
        "team",
    ),
)


def checklist(user: str) -> dict:
    named = bool(user and user != "anonymous")
    engagements = db.query_row("SELECT COUNT(*) AS n FROM engagements")["n"]
    captures = (
        db.query_row(
            "SELECT COUNT(*) AS n FROM activity WHERE action = 'capture' AND actor = ?", (user,)
        )["n"]
        if named
        else 0
    )
    standups = (
        db.query_row("SELECT COUNT(*) AS n FROM standups WHERE author = ?", (user,))["n"]
        if named
        else 0
    )
    humans = db.query_row(
        "SELECT COUNT(*) AS n FROM users WHERE kind = 'human' AND active = 1"
        " AND name != 'anonymous'"
    )["n"]
    keys = (
        db.query_row("SELECT COUNT(*) AS n FROM api_keys WHERE owner = ? AND active = 1", (user,))[
            "n"
        ]
        if named
        else 0
    )

    done = {
        "pick_name": named,
        "first_engagement": engagements > 0,
        "first_capture": captures > 0,
        "first_standup": standups > 0,
        "invite_team": humans > 1,
        "setup_key": keys > 0,
    }
    steps = [
        {"id": sid, "label": label, "done": done[sid], "link": link, "hint": hint, "scope": scope}
        for sid, label, link, hint, scope in STEPS
    ]
    remaining = [s for s in steps if not s["done"]]
    return {
        "steps": steps,
        "complete": not remaining,
        "next": remaining[0] if remaining else None,
        "progress": f"{len(steps) - len(remaining)}/{len(steps)}",
    }
