"""Shared review gate for ALL mutating agent tools, now authority-aware.

Per (agent, entity) the authority matrix grants: autonomous (direct write),
notify (direct write + team notification), review (proposal when
SKEIN_AGENT_REVIEW=1, direct otherwise - the pre-matrix behavior), or
forbidden (always refused). An expired elevated grant always returns to review.
Default is review - agents earn autonomy through approved proposals, they don't
start with it.

One thing outranks the matrix: agents/identity.py::force_review, set for the
duration of a flock member's turn. It forces the proposal path whatever the
level says and whatever SKEIN_AGENT_REVIEW is, and forbidden still outranks
IT. Write paths that skip this gate by design carry their own guard
(refuse_when_consultative); tests/test_gate_coverage.py::UNGATED_WRITERS is the list."""

import json

from .. import db, ratelimit
from ..agents import receipts
from ..agents.identity import (
    agent_identity,
    read_scoped_this_turn,
    requester_identity,
    requester_viewer,
    strong_requester,
    workspace_only_tools,
)
from ..extensions.policy import (
    PolicyEffect,
    PolicyInput,
    PolicyResource,
    PolicySubject,
    approval_fingerprint,
    current_policy_engine,
    current_policy_subject,
    policy_input_data,
)
from ..services import blockers, lexicon, review, schedule, scope, users, wording, work
from ..services.delegation import authority_status

# irreversible verbs ALWAYS go through the review inbox, even with
# SKEIN_AGENT_REVIEW off - a prompt-injected agent must never hard-delete
# the knowledge base or its own steering evidence without a human verdict.
# Edits follow the normal flag, and a note edit is NOT reversible: it
# overwrites the text, and the ledger keeps the field names only
# (services/collab.py::update_note). Only a document keeps its revisions.
# `absence` is a create, not an irreversible verb: it is here because
# docs/FEATURES.md promises an agent-filed time-away window (add_absence) is
# ALWAYS a proposal, and trimming the set to irreversible verbs breaks that.
ALWAYS_REVIEW = {"note_delete", "memory_forget", "event_cancel", "absence"}

# The matrix is keyed on the literal entity a tool passes, and the registry
# splits families (note / note_edit / note_delete). Forbidding the base entity
# therefore left every mutator open: an agent forbidden on `note` still
# rewrote an existing note's content, which is strictly worse than the
# creation the operator blocked. A grant may still be fine-grained; a
# FORBIDDEN is absolute, so authority resolves over the family and the
# strictest level wins.
# Every registry entity named <root>_<verb> belongs to <root>'s family.
# test_authority pins this against the registry so a new mutator cannot be
# added without one.
_FAMILY = {
    "document_edit": "document",
    "note_edit": "note",
    "note_delete": "note",
    "blocker_edit": "blocker",
    "promise_edit": "promise",
    "promise_settle": "promise",
    "intake_edit": "intake",
    "memory_forget": "memory",
    "question_assign": "question",
    "event_edit": "event",
    "event_cancel": "event",
}

# Registry entities that LOOK like <root>_<verb> but are not gate families.
# task_completion is filed by delegation.submit_completion, which never routes
# through gated_write - it is the sponsor's acceptance proposal, and the
# delegation trio already honors the `task` kill switch via
# delegation._check_not_forbidden. Listing it here is a decision on the
# record, which is what the parity test asks for.
_NOT_A_FAMILY = {"task_completion"}


def effective_authority(actor: str, entity: str) -> tuple[str, bool]:
    """The effective level and whether an expired grant forced review.

    ONLY forbidden propagates. An absent parent must not override a child
    grant. Expiration stays per entity, while a family kill switch stays
    absolute."""
    root = _FAMILY.get(entity)
    if root and authority_status(actor, root)["effective_level"] == "forbidden":
        return "forbidden", False
    status = authority_status(actor, entity)
    return status["effective_level"], bool(status["review_expired"])


def _creates_in_a_crew(payload: dict, requester: scope.Viewer) -> bool:
    """Whether a create lands in a crew the requester can read: declared at
    the crew tier, or under a crew-tier parent."""
    from ..services import policy_context as domain_policy

    if str(payload.get("visibility") or "") == scope.CREW:
        return True
    for key, parent in (
        ("event_id", "event"),
        ("engagement_id", "engagement"),
        ("milestone_id", "milestone"),
        ("task_id", "task"),
        # a comment's other two parents: without them a gated comment lands
        # on a crew decision or blocker while one on a crew task is refused.
        # An agent writes into a crew only as a task's delegate.
        ("decision_id", "decision"),
        ("blocker_id", "blocker"),
    ):
        parent_id = str(payload.get(key) or "")
        if parent_id.isdigit() and (
            domain_policy.existing_scoped(parent, int(parent_id), requester).get("classification")
            == scope.CREW
        ):
            return True
    return False


def gated_write(
    entity: str,
    action: str,
    payload: dict,
    direct,
    entity_id: int = 0,
    summary: str = "",
    actor: str = "",
) -> str:
    # One transaction over context resolution, the workplace decision, and the
    # resulting local mutation, so nested service transactions join it and the
    # write is all-or-nothing.
    #
    # It does NOT stop a concurrent relink from moving the resource between
    # the decision and the write: the context reads below are plain SELECTs,
    # and a transaction alone locks nothing. REST enforcement closes that with
    # policy_context.hold_resource on its atomic routes and MCP does the same;
    # this path is the one that does not. Closing it means holding the
    # resource row here FIRST, before the ledger lock the flush takes last.
    with db.transaction():
        return _gated_write_locked(
            entity,
            action,
            payload,
            direct,
            entity_id,
            summary,
            actor,
        )


def _gated_write_locked(
    entity: str,
    action: str,
    payload: dict,
    direct,
    entity_id: int = 0,
    summary: str = "",
    actor: str = "",
) -> str:
    """One gate for every agent write path (chat tools AND the MCP server) -
    per-agent authority and the review inbox see all agent traffic, so trust
    scores accrue no matter which door the agent came through."""
    actor = actor or agent_identity()
    # an empty update proposal would sail to a reviewer and only fail at
    # apply ("nothing to update") - bounce it on the agent instead. The
    # destructive ALWAYS_REVIEW verbs legitimately carry empty payloads.
    if action == "update" and not payload and entity not in ALWAYS_REVIEW:
        return json.dumps({"error": "nothing to change - pass at least one field"})
    # Same 30/min budget the REST creates use, and keyed on the SAME subject:
    # the human who asked. An actor key is one team-wide bucket, because the
    # default chat identity is the single name "agent" - person B's write is
    # refused because person A is mid-turn, under a message claiming the cap
    # is per person. An (actor, requester) key breaks the arithmetic instead:
    # agent identity is per persona, so one person addressing a 5-member
    # flock holds 5 buckets of 30 against a cap labelled 30 per person, on
    # the path where every write becomes a proposal. The requester is the
    # subject the label already names.
    #
    # Falls back to the actor for stdio MCP and the scheduler, where no human
    # stands behind the write. HTTP MCP sets the requester to the key's owner
    # (mcp_server.py), so its writes count against that person. No
    # separator, no join: a composite key collides the moment a teammate
    # picks the name on the other side of it.
    try:
        ratelimit.check("write", requester_identity() or actor)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})
    from ..services import policy_context as domain_policy

    if workspace_only_tools() and entity_id:
        visible = domain_policy.existing_scoped(entity, entity_id, scope.NOBODY)
        if str(visible.get("classification") or "") != scope.WORKSPACE:
            detail = "No workspace-visible record was found."
            receipts.record("refused", entity, detail, actor=actor)
            return json.dumps({"error": detail})
    # The agent acts for this person, so it changes only rows they can read.
    # Its writes apply as the agent, which assert_editable lets work a crew
    # row, so without this a person in no crew had their agent edit a crew
    # note, and a proposal private to them (review.requester_judges) was
    # theirs to approve. A weak viewer has no name and reads the workspace
    # tier only, which every service already enforces.
    requester = requester_viewer()
    if (
        entity_id
        and isinstance(requester, scope.Viewer)
        and requester.name
        and domain_policy.supports_resource(entity)
    ):
        readable = domain_policy.existing_scoped(entity, entity_id, requester)
        if not readable:
            detail = "No record you can read was found."
            receipts.record("refused", entity, detail, actor=actor)
            return json.dumps({"error": detail})
        # The change applies as the agent: review.approve_change applies as
        # the proposer, and every tool's direct path passes the agent's name.
        # scope.assert_editable refuses a machine actor on a private row, so a
        # proposal filed here auto-rejects on approval as "target no longer
        # exists" while the row sits on the reviewer's screen.
        if str(readable.get("classification") or "") == scope.PRIVATE:
            detail = "An agent cannot change a private record. Change it yourself."
            receipts.record("refused", entity, detail, actor=actor)
            return json.dumps({"error": detail})
    # An agent is in no crew, and the apply runs as the agent, which
    # crews.assert_writable refuses for a crew row. Resolved as the agent
    # below, the refusal read "no engagement #N" for a record the person can
    # see, or blamed a policy that no administrator can change.
    if (
        not entity_id
        and isinstance(requester, scope.Viewer)
        and requester.name
        and _creates_in_a_crew(payload, requester)
    ):
        detail = (
            "Only crew members can create records in a crew, and an agent is not a"
            " crew member. Create this record yourself."
        )
        receipts.record("refused", entity, detail, actor=actor)
        return json.dumps({"error": detail})

    # The meeting a create came out of, checked before anything is queued: a
    # proposal naming one the agent cannot read, or one narrower than the new
    # row, comes back on every approval as "no event #N", and its payload
    # names the meeting's id to every reader of the queue meanwhile.
    meeting = 0 if entity_id else int(payload.get("event_id") or 0)
    if meeting:
        try:
            schedule.check_event_link(
                meeting,
                actor=actor,
                tier=str(payload.get("visibility") or scope.WORKSPACE),
                crew_id=int(payload.get("crew_id") or 0) or None,
                label=entity,
            )
        except ValueError as exc:
            receipts.record("failed", entity, str(exc), actor=actor)
            return json.dumps({"error": str(exc)})

    try:
        if entity == "task":
            if entity_id:
                attributes = work.task_update_policy_context(entity_id, payload, actor=actor)
            else:
                attributes = work.task_create_policy_context(
                    milestone_id=int(payload.get("milestone_id") or 0),
                    engagement_id=int(payload.get("engagement_id") or 0),
                    visibility=str(payload.get("visibility") or scope.WORKSPACE),
                    crew_id=int(payload.get("crew_id") or 0),
                    actor=actor,
                )
        elif entity in {"blocker", "blocker_edit"}:
            if entity_id:
                attributes = blockers.existing_policy_context(entity_id, actor=actor)
            else:
                attributes = blockers.create_policy_context(
                    int(payload.get("task_id") or 0),
                    str(payload.get("visibility") or scope.WORKSPACE),
                    int(payload.get("crew_id") or 0),
                    actor=actor,
                )
        else:
            attributes = domain_policy.for_change(
                entity,
                entity_id,
                payload,
                actor=actor,
            )
    except (db.NotFound, PermissionError, ValueError) as exc:
        receipts.record("failed", entity, str(exc), actor=actor)
        return json.dumps({"error": str(exc)})
    project_type = str(attributes.get("project_type") or "")
    classification = str(attributes.get("classification") or "")
    if workspace_only_tools() and classification != scope.WORKSPACE:
        detail = "This shared-chat agent can use tools on workspace-visible records only."
        receipts.record("refused", entity, detail, actor=actor)
        return json.dumps({"error": detail})
    subject = current_policy_subject()
    resolved_subject = requester_identity() or actor
    if subject.name == "agent" and resolved_subject != "agent":
        subject = PolicySubject(
            resolved_subject,
            kind="human" if requester_identity() else "agent",
        )
    policy_input = PolicyInput(
        subject=subject,
        action=f"{entity}.{action}",
        resource=PolicyResource(
            entity,
            str(entity_id or ""),
            project_type,
            classification,
            attributes,
        ),
        origin="agent",
        agent=actor,
        tool=f"skein.{entity}.{action}",
        tool_effect="write",
        tool_risk="high" if entity in ALWAYS_REVIEW else "medium",
    )
    decision = current_policy_engine().decide(policy_input)
    # The decision above judged the new row's own project. Its meeting can sit
    # on another one, and the link files the row under work this subject may
    # not touch: REST refuses the same link (routes/api.py, the link routes).
    # Only a denial carries over: the row's own decision keeps its review
    # verdict and obligations, which a permitted meeting must not replace.
    meeting_denied = False
    if decision.effect != PolicyEffect.DENY and meeting:
        meeting_context = domain_policy.existing("event", meeting)
        meeting_denied = (
            current_policy_engine()
            .decide(
                PolicyInput(
                    subject=subject,
                    action=f"{entity}.{action}",
                    resource=PolicyResource(
                        "event",
                        str(meeting),
                        str(meeting_context.get("project_type") or ""),
                        str(meeting_context.get("classification") or ""),
                        meeting_context,
                    ),
                    origin="agent",
                    agent=actor,
                    tool=f"skein.{entity}.{action}",
                    tool_effect="write",
                    tool_risk="high" if entity in ALWAYS_REVIEW else "medium",
                )
            )
            .effect
            == PolicyEffect.DENY
        )
    if decision.effect == PolicyEffect.DENY or meeting_denied:
        detail = wording.write_policy_denied()
        receipts.record("refused", entity, detail, actor=actor)
        return json.dumps({"error": detail})
    # force_review outranks the matrix and the SKEIN_AGENT_REVIEW flag, and is
    # outranked by forbidden above (a kill switch never softens into a
    # proposal). Without it a flock member that earned `autonomous` writes
    # directly during a fan-out, so ONE consultative human message becomes N
    # unreviewed writes - see docs/FLOCKS.md and agents/identity.py.
    if decision.effect == PolicyEffect.PERMIT:
        try:
            # db.savepoint(), because this catch RETURNS: a return leaves the
            # gate's transaction normally, so it COMMITS. A service that wrote
            # and then raised loses its rollback - supersede_decision marks the
            # old decision superseded, record_decision raises, and the row
            # commits as superseded_by=NULL, the unrecoverable state
            # services/collab.py warns about. The savepoint also keeps the
            # failure receipt below writable: a failed statement aborts the
            # whole transaction otherwise.
            with db.savepoint():
                result = direct()
        # PermissionError as well as ValueError, and for the same reason the
        # policy-context catch above takes both: services/documents.py raises
        # it for the laundering guard and for an upload an agent may not
        # rewrite. Uncaught, it escapes the gate as a raw tool error - no
        # receipt in the transcript, and the refusal wording never reaches the
        # model that has to act on it.
        except (ValueError, PermissionError) as exc:
            receipts.record("failed", entity, str(exc), actor=actor)
            return json.dumps({"error": str(exc)})
        receipts.record(
            "wrote",
            entity,
            summary or lexicon.phrase(entity, action),
            int(result.get("id") or 0),
            actor=actor,
        )
        if "notify-team" in decision.obligations:
            from ..services.notifications import notify

            notify(
                "team",
                lambda source: f"Agent {actor} wrote {entity}.{action} #{source['id']}.",
                tier="digest",
                link="/review",
                source_entity=entity,
                source_id=int(result.get("id") or entity_id or 0),
            )
        return json.dumps(result)
    # A personal row (an addressed memory, "only me" time away, a private
    # standup) is its person's alone, whichever tool filed it. Reviewed at
    # the workspace tier, nobody could approve it and every teammate got a
    # "Review needed" notice quoting it. That holds under separated duties
    # and approver groups too (review._check_separation,
    # review._check_policy_approver).
    review_owner = review.personal_owner(entity, action, payload, entity_id)
    # Only the owner can judge a personal row's review, and a trusted-header
    # name with no key reads no private row. Filed, the review is listed to
    # nobody while the agent reports it queued. Refuse it here with the fix,
    # the way tools/portfolio.py::add_absence refuses a private window.
    strong = strong_requester()
    if (
        review_owner
        and not strong
        and requester_identity()
        and users.fold(review_owner) == users.fold(requester_identity())
    ):
        detail = wording.strong_identity_required("Approving a change to your own record")
        receipts.record("refused", entity, detail, actor=actor)
        return json.dumps({"error": detail})
    private_review = bool(review_owner) or review.requester_judges(
        strong,
        decision.approver_groups,
        decision.approver_capabilities,
    )
    # This turn read a row only the requester or their crew can read
    # (agents/identity.py::read_scoped_this_turn). Reviewed by the team, the
    # proposal payload hands that text to every teammate before anyone
    # approved sharing it, so only the requester's own review may follow.
    if not private_review and read_scoped_this_turn():
        detail = wording.scoped_read_team_review()
        receipts.record("refused", entity, detail, actor=actor)
        return json.dumps({"error": detail})
    review_owner = (review_owner or requester_identity()) if private_review else ""
    try:
        # Same reason as the direct() savepoint above: this catch RETURNS, so
        # the gate's transaction commits whatever propose_change wrote before
        # it raised, and the failure receipt below needs a live transaction.
        with db.savepoint():
            result = review.propose_change(
                entity,
                action,
                payload,
                summary=summary,
                entity_id=entity_id,
                actor=actor,
                origin="agent",
                requested_by=requester_identity(),
                policy_obligations=decision.obligations,
                approver_groups=decision.approver_groups,
                approver_capabilities=decision.approver_capabilities,
                notify_team=not private_review,
                review_visibility=scope.PRIVATE if private_review else scope.WORKSPACE,
                review_owner=review_owner,
                policy_context={
                    "input": policy_input_data(policy_input),
                    "contract": {
                        "entity": entity,
                        "action": action,
                        "entity_id": entity_id,
                        "payload": payload,
                    },
                    "approval_fingerprint": approval_fingerprint(
                        policy_input,
                        decision,
                        {
                            "entity": entity,
                            "action": action,
                            "entity_id": entity_id,
                            "payload": payload,
                        },
                    ),
                },
            )
    except ValueError as exc:
        receipts.record("failed", entity, str(exc), actor=actor)
        return json.dumps({"error": str(exc)})
    receipts.record(
        "queued",
        entity,
        summary or lexicon.phrase(entity, action),
        int(result.get("id") or 0),
        actor=actor,
    )
    return json.dumps({**result, "note": "queued for human review"})
