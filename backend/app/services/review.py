"""Pending-changes review flow: agents (and cautious humans) propose, humans
approve. Approval applies the payload through the same service registry the
rest of the platform uses, stamped origin='agent_verified'."""

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from .. import config, db
from ..public.errors import PublicError
from . import lexicon, scope, wording


@dataclass(frozen=True)
class _CurrentExtensionReview:
    request: Any
    contract: dict[str, Any] | None = None
    decision: Any | None = None
    fingerprint: str = ""


@dataclass(frozen=True)
class _ApprovalGrant:
    fingerprint: str
    decision: Any


@dataclass(frozen=True)
class _ApprovalFailure:
    error: Exception


# The verdict binds bytes, and the card shows glyphs. These format characters
# draw nothing: a bidi override made the approved text state the opposite of
# what the reviewer read, and a tag-block sentence rode into the context pack
# under agent_verified provenance. wording.INVISIBLE is the same set; the
# review page renders each one as <U+XXXX> for rows filed before this check.
def _refuse_invisible(value, path: str = "payload") -> None:
    if isinstance(value, str):
        if wording.INVISIBLE.search(value):
            raise ValueError(
                f"The proposal has an invisible format character in {path}."
                " Remove it, then propose again."
            )
    elif isinstance(value, dict):
        for key, item in value.items():
            _refuse_invisible(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _refuse_invisible(item, f"{path}[{index}]")


def _registry() -> dict:
    from . import (
        absences,
        blockers,
        collab,
        comments,
        delegation,
        documents,
        engagements,
        intake,
        memory,
        playbooks,
        promises,
        schedule,
        weekly,
        work,
    )

    return {
        "milestone": {"create": work.create_milestone, "update": work.update_milestone},
        "task": {"create": work.create_task, "update": work.update_task},
        "question": {"create": collab.ask_question, "update": collab.answer_question},
        "question_assign": {"update": collab.assign_question},
        "decision": {"create": collab.record_decision, "update": collab.supersede_decision},
        "standup": {"create": collab.post_standup},
        "note": {"create": collab.save_note},
        "document": {"create": documents.create_document},
        "document_edit": {"update": documents.edit_document},
        "note_edit": {"update": collab.update_note},
        "note_delete": {"update": collab.delete_note},
        "event": {"create": schedule.schedule_event},
        "event_edit": {"update": schedule.update_event},
        "event_cancel": {"update": schedule.cancel_event},
        "blocker": {"create": blockers.raise_blocker, "update": blockers.resolve_blocker},
        "blocker_edit": {"update": blockers.edit_blocker},
        "engagement": {
            "create": engagements.create_engagement,
            "update": engagements.update_engagement,
        },
        "intake": {"create": intake.submit_request},
        "intake_edit": {"update": intake.edit_request},
        "lesson": {"create": engagements.record_lesson},
        "playbook": {"create": playbooks.instantiate},
        "weekly_plan": {"create": weekly.apply_plan},
        "promise": {
            "create": promises.add_promise,
            "update": promises.update_promise,
        },
        "promise_edit": {"update": promises.edit_promise},
        "promise_settle": {"update": promises.update_promise},
        "memory": {"create": memory.remember},
        "memory_forget": {"update": memory.forget},
        "delegation": {"create": delegation.delegate_task},
        "task_completion": {"update": delegation.accept_completion},
        "authority": {"create": delegation.set_authority},
        "absence": {"create": absences.add_absence},
        "comment": {"create": comments.add_comment},
    }


def unappliable(entity: str, payload: dict, action: str = "create", *, entity_id: int = 0) -> str:
    """Why the service would refuse this payload at apply time, or "".

    A proposal is stored now and applied LATER, through the same service the
    REST door uses. A payload the service will refuse becomes a row that can
    only ever be rejected, and the reviewer is told why at the verdict - long
    after whoever wrote it could fix it. Worse, the row is already in the queue
    when the bound ships, so a deploy strands it.

    Task fields use the service's static validator. Relationships and
    permissions remain apply-time checks: they can change before the verdict.
    The ingester calls this for creates without an explicit action, and
    reads the invisible-character refusal here too: raised from
    propose_change it abandoned a whole paste over one line of Slack
    residue, where the line belongs in the unclassified list instead.
    """
    try:
        _refuse_invisible(payload)
    except ValueError as refusal:
        return str(refusal)
    from .intake import DETAIL_LEN
    from .work import DESCRIPTION_LEN, TITLE_LEN

    # _approve_change_locked splats a REGISTRY entity's payload beside actor=
    # and origin=, so a payload carrying either key is a TypeError at apply -
    # the generic handler resets the row to pending and the proposal
    # boomerangs in the queue forever. extension_* payloads are never splatted
    # (their apply uses the stored invocation); their fixed public keys just
    # never collide.
    requester_bound = entity in ("memory_forget", "absence")
    # approval stamps change_id on a document write (approve_change), so a
    # payload that carries one names a proposal it is not
    document_write = entity in ("document", "document_edit")
    for reserved in (
        ("actor", "origin")
        + (("requester",) if requester_bound else ())
        + (("change_id",) if document_write else ())
    ):
        if reserved in payload:
            return f"the payload cannot carry '{reserved}' - the review records it"
    if entity == "task":
        from .work import validate_task_fields

        try:
            validate_task_fields(payload, action, task_id=entity_id)
        except ValueError as exc:
            return str(exc)
    caps = {
        "milestone": (("title", TITLE_LEN), ("description", DESCRIPTION_LEN)),
        "intake": (("detail", DETAIL_LEN),),
    }
    for field, cap in caps.get(entity, ()):
        if len(str(payload.get(field) or "")) > cap:
            return f"{entity} {field} must be {cap} characters or fewer"
    # The create services' own static checks (collab.record_decision,
    # collab.save_note, collab.ask_question, blockers.raise_blocker,
    # promises.add_promise, work.create_milestone), asked here because a
    # payload they refuse came back to pending on every approval, and the
    # reviewer cannot change it. The capture grammar takes any
    # \d{4}-\d{2}-\d{2} as a date, so "review by 2026-13-45" was one such
    # payload; an agent's empty decision or "nuclear" impact was another.
    if action == "create":
        from .blockers import IMPACTS

        required = {
            "decision": (("title", "decision"), all, "decision title and text are required"),
            "note": (("topic", "content"), any, "a note needs a topic or content"),
            "question": (("question",), all, "the question text is required"),
            "promise": (("promise",), all, "the promise text is required"),
            "blocker": (("title",), all, "blocker title is required"),
        }
        if entity in required:
            fields, rule, message = required[entity]
            if not rule(str(payload.get(field) or "").strip() for field in fields):
                return message
        if entity == "blocker" and str(payload.get("impact") or "medium") not in IMPACTS:
            return f"impact must be one of {IMPACTS}"
    dated = {"decision": "review_by", "promise": "due_date", "milestone": "due_date"}
    if date_field := dated.get(entity):
        try:
            db.validate_date(
                date_field, str(payload.get(date_field) or ""), allow_clear=action == "update"
            )
        except ValueError as exc:
            return str(exc)
    if entity == "document_edit" and entity_id:
        from .documents import edit_refusal

        return edit_refusal(entity_id, payload)
    return ""


def personal_owner(entity: str, action: str, payload: dict, entity_id: int = 0) -> str:
    """The one person a proposal's row belongs to, or "".

    A memory addressed to a person, a forget of one, and a create that
    declares the private tier (a standup, time away) are readable by that
    person alone. So they alone can judge the proposal: in the team review
    nobody could approve it, and the "Review needed" notice quoted it to
    everyone. Read from the payload or the target row, never from
    review_visibility: a proposal reviewed privately for its requester
    (requester_judges) is not therefore a personal row, and exempting it
    from approver groups would let the requester bypass them.
    _check_separation exempts the whole private tier on its own terms.
    A memory addressed to an agent is no person's (_addressed)."""
    from .users import is_agent

    owner = ""
    if entity == "memory" and action == "create":
        owner = str(payload.get("user") or "")
    elif entity == "memory_forget" and entity_id:
        row = db.query_one('SELECT "user" FROM memories WHERE id = ?', (entity_id,))
        owner = str((row or {}).get("user") or "")
    elif action == "create":
        table = _TARGET_TABLE.get(entity)
        if table in scope.CLASSIFIED and table != "memories":
            tier = _declared_tier(table, payload)
            owner = tier[2] if tier[0] == scope.PRIVATE else ""
    return owner if owner and not is_agent(owner) else ""


def _personal_owner_of(change: dict) -> str:
    try:
        payload = json.loads(change.get("payload") or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return personal_owner(
        change["entity"], change["action"], payload, int(change.get("entity_id") or 0)
    )


def requester_judges(
    requester: str,
    approver_groups: tuple[str, ...] = (),
    approver_capabilities: tuple[str, ...] = (),
) -> bool:
    """Whether an agent's proposal is private to the person who drove the turn.

    `requester` is that person's name when their identity is strong, else
    "": a weak viewer reads no private row (scope.Viewer), so a proposal
    private to a trusted-header name with no key reached nobody. An
    unattended run has no requester.

    Its payload is their chat: their words, their own crew and private rows,
    the files they attached. Reviewed at the workspace tier, every teammate
    read it and got a notice quoting it. The requester's approval is what
    shares it. The team reviews instead when separated duties are on (the
    requester cannot approve, _check_separation) or when policy names
    approvers (only they can, _check_policy_approver)."""
    return (
        bool(requester)
        and not config.REVIEW_SEPARATION
        and not approver_groups
        and not approver_capabilities
    )


class DuplicateProposal(ValueError):
    """The same proposer already has this exact change pending. A ValueError,
    so every producer's existing refusal path (the gate's error receipt, the
    REST 400) carries it; the ingester reads `pending_id` to hand the line
    back as already filed instead of as unclassified."""

    def __init__(self, pending_id: int):
        self.pending_id = pending_id
        super().__init__(
            f"An identical proposal is already pending as #{pending_id}. Review that one."
        )


def propose_change(
    entity: str,
    action: str,
    payload: dict,
    summary: str = "",
    entity_id: int = 0,
    *,
    actor: str = "agent",
    origin: str = "agent",
    notify_team: bool = True,
    requested_by: str = "",
    policy_obligations: tuple[str, ...] = (),
    approver_groups: tuple[str, ...] = (),
    approver_capabilities: tuple[str, ...] = (),
    review_visibility: str = scope.WORKSPACE,
    review_crew_id: int = 0,
    review_owner: str = "",
    policy_context: dict | None = None,
) -> dict:
    """Store a proposal and its notice in one transaction."""
    with db.transaction():
        return _propose_change_locked(
            entity,
            action,
            payload,
            summary,
            entity_id,
            actor=actor,
            origin=origin,
            notify_team=notify_team,
            requested_by=requested_by,
            policy_obligations=policy_obligations,
            approver_groups=approver_groups,
            approver_capabilities=approver_capabilities,
            review_visibility=review_visibility,
            review_crew_id=review_crew_id,
            review_owner=review_owner,
            policy_context=policy_context,
        )


def _propose_change_locked(
    entity: str,
    action: str,
    payload: dict,
    summary: str = "",
    entity_id: int = 0,
    *,
    actor: str = "agent",
    origin: str = "agent",
    notify_team: bool = True,
    requested_by: str = "",
    policy_obligations: tuple[str, ...] = (),
    approver_groups: tuple[str, ...] = (),
    approver_capabilities: tuple[str, ...] = (),
    review_visibility: str = scope.WORKSPACE,
    review_crew_id: int = 0,
    review_owner: str = "",
    policy_context: dict | None = None,
) -> dict:
    reg = _registry()
    extension_entity = (entity, action) in lexicon.REVIEW_ONLY
    if entity not in reg and not extension_entity:
        raise ValueError(f"unknown entity - one of {sorted(reg)}")
    supported = action == "create" if extension_entity else action in reg[entity]
    if action not in ("create", "update") or not supported:
        raise ValueError(f"unsupported action for {entity} - create or update")
    if action == "update" and not entity_id:
        raise ValueError("entity_id required for updates")
    # a proposal a reviewer must read is bounded like any other write -
    # oversized payloads would also fail at apply and wedge in the queue
    if len(json.dumps(payload)) > 20_000:
        raise ValueError("proposal payload too large - keep it under 20k characters")
    if review_visibility not in scope.TIERS:
        raise ValueError("review visibility must be private, crew, or workspace")
    if review_visibility == scope.CREW and not review_crew_id:
        raise ValueError("a crew review must name its crew")
    encoded_policy = json.dumps(policy_context or {})
    if len(encoded_policy) > 20_000:
        raise ValueError("reviewed policy context must be under 20k characters")
    # HERE, not in one producer: the agent gate (tools/_gate.py) and the notes
    # ingester both file proposals, and a guard in either one leaves the other
    # storing rows that can never be approved.
    _refuse_invisible(payload)
    _refuse_invisible(summary, "summary")
    refusal = unappliable(entity, payload, action, entity_id=entity_id)
    if refusal:
        raise ValueError(refusal)
    # Without this check the same paste or the same agent turn, filed twice,
    # makes two pending rows, and rejecting the duplicate counts against the
    # proposer's demotion streak. The read below decides the
    # insert, so it holds the lock (CLAUDE.md): two identical filings in
    # flight both read "absent" without it. Pending rows only - a settled
    # proposal can be re-filed, which is how a rejected one gets a second try.
    # The requester is part of the key: the gate files as the agent, and two
    # people asking it for the same change are two reviews, each judged on
    # its requester (approver groups, strength). Extension invocations are
    # not keyed at all: their payload is the public part of a call whose
    # arguments live in the invocation store, so two different calls to one
    # tool read as twins, and a stale one (its definition changed) must be
    # re-filed, not pointed back at.
    if not extension_entity:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        db.name_lock(
            db.LOCK_PROPOSAL,
            hashlib.sha256(
                f"{actor}|{requested_by}|{entity}|{action}|{entity_id or 0}|{canonical}".encode()
            ).hexdigest(),
        )
        for row in db.query(
            "SELECT id, payload FROM pending_changes WHERE status = 'pending'"
            " AND proposed_by = ? AND COALESCE(requested_by, '') = ? AND entity = ?"
            " AND action = ? AND COALESCE(entity_id, 0) = ?",
            (actor, requested_by or "", entity, action, entity_id or 0),
        ):
            try:
                same = json.dumps(json.loads(row["payload"]), sort_keys=True, separators=(",", ":"))
            except ValueError:
                continue
            if same == canonical:
                raise DuplicateProposal(int(row["id"]))
    pid = db.execute(
        "INSERT INTO pending_changes (entity, entity_id, action, payload, summary,"
        " proposed_by, origin, created_at, requested_by, policy_obligations,"
        " approver_groups, approver_capabilities, review_visibility, review_crew_id,"
        " review_owner, policy_context, review_contract_version)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " RETURNING id",
        (
            entity,
            entity_id or None,
            action,
            json.dumps(payload),
            summary or f"{action} {entity}",
            actor,
            origin,
            db.now(),
            requested_by or None,
            json.dumps(tuple(dict.fromkeys(policy_obligations))),
            json.dumps(tuple(dict.fromkeys(approver_groups))),
            json.dumps(tuple(dict.fromkeys(approver_capabilities))),
            review_visibility,
            review_crew_id or None,
            review_owner,
            encoded_policy,
            1,
        ),
    )
    if review_visibility == scope.PRIVATE and review_owner:
        db.log_activity(review_owner, "propose_private_change", f"#{pid}")
    else:
        # the requester stays on the proposal row (requested_by): written
        # into the ledger, every agent row named the person behind it to
        # every teammate's feed, forever
        db.log_activity(actor, "propose_change", f"#{pid} {action} {entity}")
    # a private proposal notifies nobody: the notice quotes its summary, and
    # its owner finds it in their own queue. Every producer inherits this,
    # propose_extension_invocation included. The ROW's tier decides too, so a
    # proposal reviewed at the workspace tier about a crew or private row
    # (a separated-duties review of an agent's "only me" time away) does not
    # quote that row's summary to everyone.
    governing = _governing_tier(
        {
            "entity": entity,
            "action": action,
            "payload": json.dumps(payload),
            "entity_id": entity_id,
            "result_id": None,
            "review_visibility": review_visibility,
            "review_crew_id": review_crew_id or None,
            "review_owner": review_owner,
            "requested_by": requested_by,
        }
    )
    team_readable = governing is None or (
        isinstance(governing, tuple) and governing[0] == scope.WORKSPACE
    )
    if notify_team and team_readable:  # bulk producers send ONE summary
        from .notifications import notify

        notify(
            "team",
            (
                lambda source: (
                    f"Review needed: #{pid} {action} {entity} #{source['id']}"
                    if entity_id
                    else f"Review needed: #{pid} {summary or f'{action} {entity}'}"
                )
            ),
            tier="digest",
            link="/review",
            source_entity=entity,
            source_id=entity_id,
            pending_change_id=pid,
        )
    return {"id": pid, "status": "pending"}


def propose_extension_invocation(
    kind: str,
    public_payload: dict,
    invocation: dict,
    *,
    summary: str,
    actor: str,
    requested_by: str,
    policy_obligations: tuple[str, ...] = (),
    approver_groups: tuple[str, ...] = (),
    approver_capabilities: tuple[str, ...] = (),
    review_visibility: str = scope.WORKSPACE,
    review_crew_id: int = 0,
    review_owner: str = "",
    policy_input=None,
) -> dict:
    """Create one review and keep its executable arguments out of the queue."""
    if kind not in ("tool", "workflow", "mcp_tool", "core_tool", "public_command"):
        raise ValueError("extension review kind is not supported")
    stored_invocation = {**invocation, "kind": kind}
    encoded = json.dumps(stored_invocation)
    if len(encoded) > 20_000:
        raise ValueError("reviewed invocation must be under 20k characters")
    policy_context = None
    if policy_input is not None:
        from ..extensions.policy import policy_input_data

        policy_context = {
            "kind": "extension",
            "input": policy_input_data(policy_input),
        }
    with db.transaction():
        proposal = propose_change(
            f"extension_{kind}",
            "create",
            public_payload,
            summary,
            actor=actor,
            origin=(
                "agent" if kind in ("tool", "mcp_tool", "core_tool", "public_command") else "human"
            ),
            requested_by=requested_by,
            policy_obligations=policy_obligations,
            approver_groups=approver_groups,
            approver_capabilities=approver_capabilities,
            review_visibility=review_visibility,
            review_crew_id=review_crew_id,
            review_owner=review_owner,
            policy_context=policy_context,
        )
        db.execute(
            "INSERT INTO extension_review_invocations"
            " (change_id, kind, invocation) VALUES (?, ?, ?)",
            (proposal["id"], kind, encoded),
        )
    return proposal


def _check_reviewer(actor: str) -> None:
    """Verdicts are human work. No tool exposes approve/reject, but the REST
    path resolves any X-User - an agent identity must be refused here too."""
    from .users import is_agent

    if is_agent(actor):
        raise ValueError(f"'{actor}' is an agent identity - proposals are judged by humans")


def _check_separation(change: dict, actor: str) -> None:
    """Refuse an approver who is the reason the proposal exists.

    Approval only. Rejection stays open to everyone qualified, because a rule
    that traps a proposal in the queue is worse than one person declining it.
    Names are folded the way identity_names folds them, so a different case or
    Unicode form is the same person here too.
    """
    if not config.REVIEW_SEPARATION:
        return
    from ..identity_names import fold_identity

    folded = fold_identity(actor)
    originators = {
        fold_identity(str(change.get(column) or "")) for column in ("requested_by", "proposed_by")
    }
    # A personal row (personal_owner) and any proposal governed at the
    # private tier (a personal MCP call, a governed tool call on a private
    # row) are readable by that one person (_assert_judgeable): refused
    # here, the proposal waits for an approver who cannot exist, and the
    # owner's only way out is a rejection that counts against the agent.
    owner = _personal_owner_of(change)
    if owner and fold_identity(owner) == folded:
        return
    tier = _governing_tier(change)
    if isinstance(tier, tuple) and tier[0] == scope.PRIVATE and fold_identity(tier[2]) == folded:
        return
    if folded and folded in originators:
        raise PermissionError(
            "This proposal came from you. Separated review duties are on,"
            " so a different qualified person must approve it."
        )


def _check_team_memory_approver(change: dict, actor: str) -> None:
    """Refuse the person who filed a memory for the team as its approver.

    A memory addressed to nobody steers every teammate's agent, so another
    teammate admits it: memory.propose_team_memory and
    memory.propose_engagement_memory file these. Approval only: the author's
    rejection withdraws the proposal. An agent's team memory has a human
    judge already."""
    if change["entity"] != "memory" or change.get("origin") != "human":
        return
    try:
        payload = json.loads(change.get("payload") or "{}")
    except ValueError:
        payload = {}
    if isinstance(payload, dict) and payload.get("user"):
        return
    from ..identity_names import fold_identity

    authors = {
        fold_identity(str(change.get(column) or "")) for column in ("requested_by", "proposed_by")
    }
    if fold_identity(actor) in authors:
        raise PermissionError(
            "You filed this memory for the team. Another teammate must approve it."
        )


def _check_policy_approver(
    change: dict,
    groups: tuple[str, ...],
    capabilities: tuple[str, ...],
) -> dict[str, list[str]]:
    # A personal row reaches its person alone (personal_owner), so no
    # policy-named approver can read its proposal, and with the requirement
    # kept it waited for a verdict nobody could give. Its person judges it:
    # approver groups govern shared rows only (docs/EXTENSIONS.md).
    if _personal_owner_of(change):
        return {"matched_groups": [], "matched_capabilities": []}
    required_groups = set(json.loads(change.get("approver_groups") or "[]"))
    required_capabilities = set(json.loads(change.get("approver_capabilities") or "[]"))
    missing_groups = required_groups - set(groups)
    missing_capabilities = required_capabilities - set(capabilities)
    if missing_groups or missing_capabilities:
        raise PermissionError("This approval requires the configured workplace approver.")
    return {
        "matched_groups": sorted(required_groups & set(groups)),
        "matched_capabilities": sorted(required_capabilities & set(capabilities)),
    }


def _personal_mcp_owner(change: dict) -> str:
    """The owner of the personal MCP server a proposed call runs on, or "".

    requested_by, not the name inside the payload's personal:<owner>:<name>
    server id: a personal tool joins only its owner's own turn
    (team_agent.build_agent), so the requester IS the owner, and
    users.rename_user moves requested_by but never rewrites the payload.
    Read from the payload, a renamed owner would be refused both verdicts."""
    if change.get("entity") != "extension_mcp_tool":
        return ""
    try:
        payload = json.loads(change.get("payload") or "{}")
    except ValueError:
        return ""
    server = str(payload.get("server") or "") if isinstance(payload, dict) else ""
    if not server.startswith("personal:"):
        return ""
    return str(change.get("requested_by") or "") or server[len("personal:") :].rsplit(":", 1)[0]


def _check_personal_mcp_judge(
    change: dict,
    actor: str,
    groups: tuple[str, ...],
    capabilities: tuple[str, ...],
    strong: bool,
) -> None:
    """A personal MCP call runs on its owner's sealed credential and returns
    their data, so only its owner or a reviewer the policy names can judge
    it. An empty requirement opens it to nobody else: at the workspace tier
    any teammate could run the call and read the result.

    Callers run it before _revalidate_policy too, on the stored requirement:
    that refresh starts the owner's connection (agents/mcp_tools.py::
    _governed), and a reviewer who can never judge the call must not cause
    one."""
    owner = _personal_mcp_owner(change)
    if not owner:
        return
    from ..identity_names import fold_identity

    # the owner, proved: a bare X-User naming the owner on a proposal the
    # team can read would otherwise pass and start the owner's connection
    if strong and fold_identity(actor) == fold_identity(owner):
        return
    required_groups = set(json.loads(change.get("approver_groups") or "[]"))
    required_capabilities = set(json.loads(change.get("approver_capabilities") or "[]"))
    if (
        not (required_groups or required_capabilities)
        or required_groups - set(groups)
        or required_capabilities - set(capabilities)
    ):
        raise PermissionError(
            "This call runs on its owner's personal MCP server. Only its owner or a"
            " configured workplace approver can judge it."
        )


def _owns_private(change: dict, actor: str) -> bool:
    """Whether the actor owns this private review, which approvers cannot read."""
    if change.get("review_visibility") != scope.PRIVATE:
        return False
    from ..identity_names import fold_identity

    owner = fold_identity(str(change.get("review_owner") or ""))
    return bool(owner) and owner == fold_identity(actor)


def _withdraws(change: dict, actor: str, strong: bool) -> bool:
    """Whether a strong actor is withdrawing their own request. A rejection
    can do that whenever they can still read the proposal (_assert_judgeable
    runs first): it runs nothing and judges nobody else's work.
    Without it, a requirement added after filing (a relink, a policy change)
    strands a private review that its approvers cannot read, and the owner
    of a personal MCP call cannot drop their own call."""
    if not strong:
        return False
    from ..identity_names import fold_identity

    folded = fold_identity(actor)
    if _owns_private(change, actor) or fold_identity(_personal_mcp_owner(change)) == folded:
        return True
    return fold_identity(str(change.get("requested_by") or "")) == folded


def _sponsor_of(change: dict) -> str:
    """The task's CURRENT sponsor for a task_completion proposal ('' for
    everything else) - looked up at verdict time, so a re-delegation moves
    the verdict to the new sponsor."""
    if change["entity"] != "task_completion" or not change["entity_id"]:
        return ""
    task = db.query_one("SELECT sponsor FROM tasks WHERE id = ?", (change["entity_id"],))
    return (task["sponsor"] or "") if task else ""


def _sponsor_override(change: dict, actor: str, note: str) -> str:
    """Acceptance verdicts belong to the sponsor - they judged the work, so
    their verdict is the trust label. Anyone else may still act, but only
    with a reason on record (the sponsor is away, gone, or asked them to),
    and the verdict is marked an override so it never feeds a streak.
    Returns a label for the activity log when this verdict is an override,
    else ''."""
    if change["entity"] != "task_completion":
        return ""
    sponsor = _sponsor_of(change)
    if sponsor and actor == sponsor:
        return ""
    if not sponsor:
        # reassignment cleared the delegation: nobody sponsors this proposal
        # anymore, so NO verdict on it is a trust signal - reason required
        if not note.strip():
            raise ValueError(
                f"task #{change['entity_id']}'s delegation was cleared -"
                " judging this orphaned acceptance needs a note saying why"
            )
        return "orphaned delegation"
    if not note.strip():
        raise ValueError(
            f"task #{change['entity_id']} is sponsored by {sponsor} - acting"
            " for them needs a note saying why (it goes on the record)"
        )
    return sponsor


def _claim(
    change_id: int,
    new_status: str,
    note: str,
    actor: str,
    strong: bool = False,
    override: bool = False,
) -> None:
    """Compare-and-swap the pending -> reviewed transition so concurrent
    approve/reject calls can't both act on the same change."""
    claimed = db.execute_rowcount(
        "UPDATE pending_changes SET status = ?, reviewed_by = ?, review_note = ?,"
        " reviewed_at = ?, reviewed_strong = ?, reviewed_override = ?"
        " WHERE id = ? AND status = 'pending'",
        (new_status, actor, note, db.now(), int(strong), int(override), change_id),
    )
    if not claimed:
        change = db.query_one("SELECT status FROM pending_changes WHERE id = ?", (change_id,))
        if not change:
            raise db.NotFound(f"pending change #{change_id} not found")
        raise ValueError(f"change #{change_id} already {change['status']}")


def _assert_judgeable(change: dict, viewer: scope.Viewer) -> None:
    """A verdict on a row you cannot read is refused, in the same words as a
    proposal that does not exist.

    `_readable` hides these from the queue and `change_diff` returns no diff,
    but the VERDICT endpoints took a bare id - so a caller in no crew could
    walk ids and approve a proposal whose payload then overwrote a crew note's
    content, or applied a note_delete / memory_forget / event_cancel. The
    apply runs as `change["proposed_by"]`, an agent slug, and scope.is_machine
    lets a machine work a crew row on purpose, so assert_editable inside the
    handler never refuses it. This is the only place that can.

    NotFound with the same sentence as an absent proposal: any other wording
    tells the caller that #12 exists and is scoped (scope.missing).
    """
    tier = _governing_tier(change)
    # a VANISHED target is not refused here, unlike _readable: there is no row
    # left to protect, and approve_change has its own auto-reject path for it
    # ("target vanished") that a 404 would hide behind the wrong sentence.
    # _readable still drops it from the LIST, where the summary would show.
    if not isinstance(tier, tuple):  # None (unscoped) or "gone" (deleted)
        return
    if not scope.can_read(tier[0], tier[1], viewer, tier[2]):
        raise db.NotFound(f"pending change #{change['id']} not found")


def _extension_execution_status(result: dict, kind: str) -> str:
    if result.get("status") == "completion_unknown":
        return "completion_unknown"
    # Only the tool executors have a closed status vocabulary. A public
    # command returns the row it wrote, and a task row's own status is not
    # an execution outcome.
    if kind in ("mcp_tool", "tool") and result.get("status") in ("failed", "timed_out", "refused"):
        return "failed"
    workflow = result.get("workflow")
    if isinstance(workflow, dict) and workflow.get("status") == "completion_unknown":
        return "completion_unknown"
    return "approved"


def _extension_error_code(result: dict) -> str:
    if result.get("error_code"):
        return str(result["error_code"])
    workflow = result.get("workflow")
    return str(workflow.get("error_code") or "") if isinstance(workflow, dict) else ""


def approve_change(
    change_id: int,
    note: str = "",
    *,
    actor: str = "system",
    strong: bool = False,
    viewer: scope.Viewer = scope.NOBODY,
    reviewer_groups: tuple[str, ...] = (),
    reviewer_capabilities: tuple[str, ...] = (),
    administrator: bool = False,
    extension_executor: Callable[[dict, int], dict] | None = None,
    policy_registry=None,
) -> dict:
    # Serialize current-state policy resolution, the verdict claim, and the
    # resulting write, so a project relink or a policy-relevant state change
    # cannot race a durable approval. Nested service transactions join this
    # one. The boundary is the transaction plus the target-row hold that
    # _approve_change_locked takes once it knows what the proposal is about
    # (services/policy_context.py::hold_resource) - a read alone locks
    # nothing.
    with db.transaction():
        result = _approve_change_locked(
            change_id,
            note,
            actor=actor,
            strong=strong,
            viewer=viewer,
            reviewer_groups=reviewer_groups,
            reviewer_capabilities=reviewer_capabilities,
            administrator=administrator,
            extension_executor=extension_executor,
            policy_registry=policy_registry,
        )
    if isinstance(result, _ApprovalFailure):
        raise result.error
    return result


def _settle_vanished(change: dict, actor: str, missing: str) -> _ApprovalFailure:
    """Reject a proposal whose target row is deleted. reviewed_strong is
    cleared for the same reason as the terminal branch in
    _approve_change_locked: nobody judged this work, so it must not reach
    the streak."""
    db.execute(
        "UPDATE pending_changes SET status = 'rejected', reviewed_by = ?, reviewed_at = ?,"
        " reviewed_strong = 0, review_note = ? WHERE id = ?",
        (actor, db.now(), f"auto-rejected - target vanished: {missing}", change["id"]),
    )
    db.log_activity(actor, "reject_change", f"#{change['id']} (target vanished)")
    _clear_review_ping(change["id"])
    return _ApprovalFailure(
        ValueError(
            f"could not apply {change['entity']}.{change['action']}: {missing}"
            " - proposal auto-rejected (its target no longer exists)"
        )
    )


def _approve_change_locked(
    change_id: int,
    note: str = "",
    *,
    actor: str = "system",
    strong: bool = False,
    viewer: scope.Viewer = scope.NOBODY,
    reviewer_groups: tuple[str, ...] = (),
    reviewer_capabilities: tuple[str, ...] = (),
    administrator: bool = False,
    extension_executor: Callable[[dict, int], dict] | None = None,
    policy_registry=None,
) -> dict | _ApprovalFailure:
    _check_reviewer(actor)
    change = db.query_one("SELECT * FROM pending_changes WHERE id = ?", (change_id,))
    if not change:
        raise db.NotFound(f"pending change #{change_id} not found")
    # Hold the row the verdict is ABOUT, now that the proposal says which one.
    # The policy is re-evaluated below against that row's current state, and a
    # relink landing between the two would settle the proposal under a rule
    # chosen for the project it used to belong to.
    from . import policy_context

    try:
        payload = json.loads(change.get("payload") or "{}")
    except ValueError:
        payload = {}
    if change["entity"] in ("delegation", "authority") and isinstance(payload, dict):
        # Both applies claim the agent's name, and users.rename_user claims it
        # and then rewrites this task and this proposal. Claimed after either
        # row, the two deadlock (tests/test_lock_order.py). Normalized the way
        # users.ensure_agent_identity does it, or the keys differ.
        from ..identity_names import fold_identity

        agent = str(payload.get("agent") or "").strip()[:64]
        db.name_lock(db.LOCK_IDENTITY, fold_identity(agent))
    # An update is about entity_id. A create's policy context comes from the
    # parent its payload names (policy_context.for_change), so hold that.
    # task_completion is about its task: held under any other name, the
    # apply locks the proposal row and then the task, the reverse of a
    # direct close (work.update_task), and the two deadlock.
    if change.get("entity_id"):
        held = "task" if change["entity"] == "task_completion" else str(change["entity"])
        policy_context.hold_resource(held, int(change["entity_id"]))
    else:
        # top down, the order engagements.update_engagement locks a rename
        # in (the engagement, then its milestones); bottom up, the two
        # deadlock. The meeting comes FIRST: schedule.update_event holds the
        # event and then, relinking it, its new engagement, and the create
        # services probe the event before their insert checks the engagement.
        # Taken after the engagement here, the two deadlock.
        for key, parent in (
            ("event_id", "event"),
            ("engagement_id", "engagement"),
            ("milestone_id", "milestone"),
            ("task_id", "task"),
            # a comment's other parents (services/comments.py), held before the
            # policy refresh reads a blocker's project through its task
            ("decision_id", "decision"),
            ("blocker_id", "blocker"),
        ):
            if isinstance(payload, dict) and str(payload.get(key) or "").isdigit():
                policy_context.hold_resource(parent, int(payload[key]))
    _assert_judgeable(change, viewer)
    # settle the already-reviewed case before any gating, so a non-sponsor
    # isn't told to fetch a note for a verdict that already happened
    if change["status"] != "pending":
        raise ValueError(f"change #{change_id} already {change['status']}")
    # Before the policy refresh: it reads the deleted row
    # (policy_context.for_change) and raises NotFound, so the proposal stayed
    # pending, and _readable lists a deleted target to nobody.
    if _target_tier(change) == "gone":
        return _settle_vanished(change, actor, "the record was deleted")
    _check_personal_mcp_judge(change, actor, reviewer_groups, reviewer_capabilities, strong)
    approval_grant = _revalidate_policy(
        change,
        policy_registry,
        reviewer_groups,
        reviewer_capabilities,
    )
    # again on the requirement the refresh recomputed: one that is now empty
    # leaves the call to its owner
    _check_personal_mcp_judge(change, actor, reviewer_groups, reviewer_capabilities, strong)
    _check_separation(change, actor)
    _check_team_memory_approver(change, actor)
    try:
        qualifications: dict[str, Any] = _check_policy_approver(
            change,
            reviewer_groups,
            reviewer_capabilities,
        )
    except PermissionError:
        if _owns_private(change, actor):
            raise PermissionError(
                "This proposal now needs a configured workplace approver, who cannot"
                " see a private proposal. Reject it to withdraw it, then ask again."
            ) from None
        raise
    # The direct authority endpoint requires an administrator. The proposal
    # path must not be the weaker door to the same kill switch.
    if change["entity"] == "authority":
        if not strong:
            raise ValueError(wording.strong_identity_required("Authority changes"))
        if not administrator:
            raise PermissionError(wording.not_administrator(actor, "approve an authority change"))

    # resolve the handler BEFORE claiming - a stale entity/action must not
    # leave the row marked approved with nothing applied
    is_extension = (change["entity"], change["action"]) in lexicon.REVIEW_ONLY
    executor = extension_executor
    if is_extension:
        if executor is None:
            raise ValueError("this extension review needs the composed application executor")
        stored = db.query_one(
            "SELECT * FROM extension_review_invocations WHERE change_id = ?",
            (change_id,),
        )
        if stored is None:
            raise ValueError("the reviewed extension invocation is missing")
        invocation = json.loads(stored["invocation"])
        invocation_kind = str(stored["kind"])
        if approval_grant is not None:
            from ..extensions.policy import policy_decision_data

            invocation["_approval_grant"] = approval_grant.fingerprint
            invocation["_approval_decision"] = policy_decision_data(approval_grant.decision)
        fn = None
    else:
        try:
            fn = _registry()[change["entity"]][change["action"]]
        except KeyError as exc:
            raise ValueError(f"no handler for {change['entity']}.{change['action']}") from exc
    payload = json.loads(change["payload"])
    sponsor = _sponsor_override(change, actor, note)
    _claim(change_id, "approved", note, actor, strong, override=bool(sponsor))
    db.execute(
        "UPDATE pending_changes SET reviewer_qualifications = ? WHERE id = ?",
        (json.dumps(qualifications), change_id),
    )
    try:
        # The verdict claim belongs to the outer transaction. The apply gets a
        # savepoint of its own. If it fails, roll back its partial domain writes
        # before the handler records a durable pending or rejected settlement.
        with db.savepoint():
            if is_extension:
                if executor is None:
                    raise ValueError("the extension review executor is missing")
                result = executor(invocation, change_id)
                execution_status = _extension_execution_status(result, invocation_kind)
                db.execute(
                    "UPDATE extension_review_invocations SET status = ?, result = ?,"
                    " error_code = ?, executed_at = ? WHERE change_id = ?",
                    (
                        execution_status,
                        json.dumps(result),
                        _extension_error_code(result),
                        db.now(),
                        change_id,
                    ),
                )
            else:
                # Compound applies (playbook, weekly_plan) land atomically or
                # not at all. A failed apply returns safely to the review queue.
                if fn is None:
                    raise ValueError("the core review handler is missing")
                # A stored proposal can predate a static check added since.
                # Repeating approval cannot fix its fields, so it must leave
                # the queue (TerminalReject below) rather than return to
                # pending on every verdict.
                refusal = unappliable(
                    change["entity"],
                    payload,
                    change["action"],
                    entity_id=int(change["entity_id"] or 0),
                )
                if refusal:
                    raise db.TerminalReject(refusal)
                # authorship stays with the proposer: created_by must say who
                # wrote it, not who clicked approve (the verdict is recorded on
                # the pending_changes row + activity)
                author = change["proposed_by"] or actor
                # authority alone applies as the REVIEWER: the verdict is the
                # substantive act (this path already requires a strong
                # administrator), and `updated_by`/the ledger answer "who
                # granted this" - a streak-filed promotion otherwise records
                # the scheduler as the granter of a human-authorized elevation.
                if change["entity"] == "authority":
                    author = actor
                if change["entity"] in ("memory_forget", "absence"):
                    # The proposer owns the provenance, not the targeted memory.
                    # Overwrite even a legacy payload's requester: model-authored
                    # arguments cannot authorize removal of somebody else's row,
                    # or make a private window about somebody else.
                    payload["requester"] = change.get("requested_by") or author
                if change["entity"] == "absence":
                    # a proposal filed before the tool named a tier meant the
                    # roster, and absences.add_absence now reads no tier as
                    # "only the person away"
                    payload.setdefault("visibility", scope.WORKSPACE)
                if change["entity"] == "delegation":
                    # a new agent identity is minted only on a strong verdict
                    # (services/delegation.py::delegate_task)
                    payload["mint_authorized"] = bool(strong)
                if change["entity"] in ("document", "document_edit"):
                    # the revision names the proposal it came from
                    # (docs/intent/document-revisions.md, D8)
                    payload["change_id"] = change["id"]
                if change["action"] == "update":
                    result = fn(
                        change["entity_id"], **payload, actor=author, origin="agent_verified"
                    )
                else:
                    result = fn(**payload, actor=author, origin="agent_verified")
    except db.NotFound as exc:
        # the proposal's own target vanished (event cancelled via REST, row
        # hard-deleted): re-approving can never succeed, so a pending reset
        # would boomerang forever - settle it as rejected, on the record
        return _settle_vanished(change, actor, str(exc))
    except db.TerminalReject as exc:
        # a permanent policy block (an agent's own delegated-done proposal):
        # re-approving can never succeed, so settle it rejected like a vanished
        # target instead of resetting to pending, where it would clutter the
        # queue until a human rejected it by hand
        # reviewed_strong is cleared with it. `_claim` stamped the reviewer's
        # own strength a moment ago, and the demotion streak counts consecutive
        # strong non-override rejections (services/delegation.py::trust_scores)
        # - so an automatic settle of a moot proposal would read as a human
        # judging the agent's work badly, and walk it down a rung for work
        # nobody rejected.
        db.execute(
            "UPDATE pending_changes SET status = 'rejected', reviewed_strong = 0,"
            " review_note = ? WHERE id = ?",
            (f"auto-rejected - {exc}", change_id),
        )
        db.log_activity(actor, "reject_change", f"#{change_id} (not applicable)")
        _clear_review_ping(change_id)
        return _ApprovalFailure(ValueError(f"could not apply and auto-rejected: {exc}"))
    except Exception as exc:
        # ANY OTHER failure (IntegrityError, lock timeout, stale state)
        # resets the claim - an approved-but-never-applied proposal would
        # vanish from the queue. The reviewer's note survives the reset.
        busy = isinstance(exc, db.BUSY_ERRORS)
        from ..agents.mcp_tools import MCPServerNotReady
        from ..extensions.registry import DirectoryOutage

        # An input error's text is written for the reader (a TypeError is a
        # proposal payload with a field its service does not take). Anything
        # else is our own state (a storage fault, a bug) and its text can carry
        # server paths or Postgres internals, which neither the note nor the
        # response may repeat: main.py's handlers answer it without them.
        said_for_reader = isinstance(exc, (ValueError, TypeError, PublicError)) or (
            isinstance(exc, PermissionError) and exc.errno is None
        )
        failure = (
            "the database was busy"
            if busy
            else str(exc)
            if said_for_reader
            else "an internal error. Read the server log"
        )
        if not busy and not said_for_reader:
            logging.getLogger("skein.review").exception(
                "apply failed for %s.%s", change["entity"], change["action"]
            )
        db.execute(
            "UPDATE pending_changes SET status = 'pending', reviewed_by = NULL,"
            " reviewed_at = NULL, reviewed_strong = 0, reviewed_override = 0,"
            " reviewer_qualifications = '{}', review_note = ? WHERE id = ?",
            (f"apply failed: {failure}" + (f" (reviewer note: {note})" if note else ""), change_id),
        )
        if is_extension:
            db.execute(
                "UPDATE extension_review_invocations SET status = 'pending',"
                " error_code = 'EXECUTION_FAILED' WHERE change_id = ?",
                (change_id,),
            )
        # A busy database, a connection that dropped between
        # _revalidate_policy and the call (another request's forget or
        # deadline strike), and a directory that stopped answering before
        # the executor's own requester refresh are 503 with Retry-After
        # (main.py), not a 400 that reads as a bad request. Our own faults
        # go to main.py's handlers as they are: a 500 without internals.
        if busy or not said_for_reader or isinstance(exc, (MCPServerNotReady, DirectoryOutage)):
            return _ApprovalFailure(exc)
        return _ApprovalFailure(
            ValueError(f"could not apply {change['entity']}.{change['action']}: {exc}")
        )

    db.execute(
        "UPDATE pending_changes SET result_id = ? WHERE id = ?", (result.get("id"), change_id)
    )
    applied = f"#{result['id']}" if result.get("id") is not None else "applied"
    db.log_activity(
        actor,
        "approve_change",
        f"#{change_id} -> {change['entity']} {applied}"
        + (f" (accepted for {sponsor})" if sponsor else ""),
    )
    _clear_review_ping(change_id)
    response = {"id": change_id, "status": "approved", "result": result}
    if is_extension:
        response["execution_status"] = _extension_execution_status(result, invocation_kind)
        response["execution_error_code"] = _extension_error_code(result)
    return response


def _revalidate_policy(
    change: dict,
    registry,
    reviewer_groups: tuple[str, ...],
    reviewer_capabilities: tuple[str, ...],
    *,
    approving: bool = True,
) -> _ApprovalGrant | None:
    """Refresh and re-evaluate the policy that created a core proposal."""
    saved = json.loads(change.get("policy_context") or "{}")
    if not saved:
        if approving and _legacy_review_needs_binding(change, registry):
            raise PermissionError(
                "The reviewed action has no policy binding. Request a new review."
            )
        return None
    if registry is None:
        raise PermissionError("The reviewed policy cannot be refreshed.")
    policy_data = saved.get("input")
    if not isinstance(policy_data, dict):
        raise PermissionError("The reviewed policy context is invalid.")
    if saved.get("kind") == "extension":
        subject_data = policy_data.get("subject")
        if not isinstance(subject_data, dict):
            raise PermissionError("The reviewed requester identity is invalid.")
        from ..extensions.policy import (
            PolicyEffect,
            policy_input_from_data,
            policy_subject_from_data,
        )

        saved_subject = policy_subject_from_data(subject_data)
        # Rejection never executes the invocation. Resolve the executable
        # contract before refreshing its requester so removal of an entire
        # workplace module (including its directory resolver) cannot strand a
        # durable proposal forever. Approval still requires a current
        # directory identity and remains closed.
        # A rejection's failures here propagate: _reject_change_locked is
        # the one place that settles them, and it decides whether the stored
        # approver requirement stands.
        if not approving:
            saved_current = policy_input_from_data(policy_data, saved_subject)
            _current_extension_review(change, registry, saved_current, approving=False)
        subject = registry.refresh_subject(saved_subject)
        current = policy_input_from_data(policy_data, subject)
        try:
            state = _current_extension_review(
                change,
                registry,
                current,
                approving=approving,
            )
        except (KeyError, TypeError, ValueError, PublicError) as exc:
            from ..agents.mcp_tools import MCPServerNotReady

            # It names its own fix (wait, then approve again). "Request a new
            # review" sends the reviewer to a new proposal that fails the
            # same way.
            if not approving or isinstance(exc, MCPServerNotReady):
                raise
            raise PermissionError(
                "The reviewed extension contract cannot be refreshed. Request a new review."
            ) from exc
        decision = state.decision or registry.policy_engine.decide(state.request)
        if decision.effect == PolicyEffect.DENY:
            _moot(change, approving, "The current workplace policy denies this reviewed action.")
        # The next qualification check must use current requirements. Reusing
        # the proposal-time group would let a removed group reject work or
        # require a reviewer to hold both the old and new grants.
        change["approver_groups"] = json.dumps(
            decision.approver_groups if decision.effect == PolicyEffect.REVIEW else ()
        )
        change["approver_capabilities"] = json.dumps(
            decision.approver_capabilities if decision.effect == PolicyEffect.REVIEW else ()
        )
        if not approving:
            return None
        if state.fingerprint:
            return _ApprovalGrant(state.fingerprint, decision)
        if state.contract is None:
            return None
        from ..extensions.policy import approval_fingerprint

        return _ApprovalGrant(
            approval_fingerprint(state.request, decision, state.contract),
            decision,
        )
    contract = saved.get("contract")
    if not isinstance(contract, dict):
        raise PermissionError("The reviewed policy context is invalid.")
    expected = {
        "entity": change["entity"],
        "action": change["action"],
        "entity_id": int(change.get("entity_id") or 0),
        "payload": json.loads(change["payload"]),
    }
    if contract != expected:
        raise PermissionError("The reviewed action no longer matches its policy context.")
    subject_data = policy_data.get("subject")
    if not isinstance(subject_data, dict):
        raise PermissionError("The reviewed requester identity is invalid.")
    from ..extensions.policy import (
        PolicyEffect,
        policy_input_from_data,
        policy_subject_from_data,
    )

    saved_subject = policy_subject_from_data(subject_data)
    subject = registry.refresh_subject(saved_subject)
    current = policy_input_from_data(policy_data, subject)
    from ..extensions.policy import PolicyResource
    from . import policy_context as domain_policy

    actual = domain_policy.for_change(
        change["entity"],
        int(change.get("entity_id") or 0),
        expected["payload"],
        actor=str(current.agent or subject.name),
    )
    if change["entity"] == "playbook":
        from . import playbooks

        expected_digest = str(expected["payload"].get("expected_definition_digest") or "")
        if not expected_digest:
            _moot(
                change,
                approving,
                "The reviewed playbook has no content digest. Request a new review.",
            )
        else:
            slug = str(expected["payload"].get("slug") or "")
            try:
                definition = playbooks.get_playbook(slug)
            except ValueError:
                _moot(
                    change,
                    approving,
                    "The reviewed playbook is no longer available. Request a new review.",
                )
            else:
                if not playbooks.definition_digest_matches(expected_digest, definition):
                    _moot(change, approving, "The reviewed playbook changed. Request a new review.")
    current = replace(
        current,
        resource=PolicyResource(
            current.resource.type,
            current.resource.id,
            str(actual.get("project_type") or ""),
            str(actual.get("classification") or ""),
            actual,
        ),
    )
    decision = registry.policy_engine.decide(current)
    if decision.effect == PolicyEffect.DENY:
        _moot(change, approving, "The current workplace policy denies this reviewed action.")
    change["approver_groups"] = json.dumps(
        decision.approver_groups if decision.effect == PolicyEffect.REVIEW else ()
    )
    change["approver_capabilities"] = json.dumps(
        decision.approver_capabilities if decision.effect == PolicyEffect.REVIEW else ()
    )
    return None


def _moot(change: dict, approving: bool, reason: str) -> None:
    """A contract that can no longer run: it changed, or the current policy
    denies it. Approval refuses it. A rejection of it judged nothing the
    agent did, so it is marked stale and does not count
    toward a demotion streak (delegation.trust_scores); unmarked, it would
    count as a strong verdict on the agent's work."""
    if approving:
        raise PermissionError(reason)
    change["_stale_contract"] = True


def _legacy_review_needs_binding(change: dict, registry) -> bool:
    """Return true when an old agent review reaches a composed policy boundary."""
    if registry is None:
        return False
    if int(change.get("review_contract_version") or 0) >= 1:
        return False
    return (change["entity"], change["action"]) in lexicon.REVIEW_ONLY or change.get(
        "origin"
    ) == "agent"


def _current_extension_review(
    change: dict,
    registry,
    current,
    *,
    approving: bool,
) -> _CurrentExtensionReview:
    """Resolve mutable extension resources again before either verdict."""
    stored = db.query_one(
        "SELECT kind, invocation FROM extension_review_invocations WHERE change_id = ?",
        (change["id"],),
    )
    if stored is None:
        raise PermissionError("The reviewed extension invocation is missing.")
    try:
        invocation = json.loads(stored["invocation"])
    except (TypeError, ValueError) as exc:
        raise PermissionError("The reviewed extension invocation is invalid.") from exc
    kind = str(stored["kind"] or "")
    if kind == "core_tool":
        from ..agents.core_tools import reviewed_policy_input

        request = reviewed_policy_input(invocation, current.subject)
        tool_use = invocation.get("tool_use")
        if not isinstance(tool_use, dict):
            raise ValueError("the reviewed stock tool call is invalid")
        return _CurrentExtensionReview(
            request,
            {
                "tool": str(invocation.get("tool") or ""),
                "input": tool_use.get("input") or {},
            },
        )
    if kind == "tool":
        tool = registry.tool(str(invocation.get("tool") or ""))
        if invocation.get("version") != tool.version:
            _moot(change, approving, "The reviewed tool contract changed.")
        arguments = invocation.get("arguments")
        if not isinstance(arguments, dict):
            raise PermissionError("The reviewed tool arguments are invalid.")
        try:
            validated = tool.input_schema.model_validate(arguments)
            resource = tool.resource(validated) if tool.resource else current.resource
        except (TypeError, ValueError) as exc:
            raise PermissionError("The reviewed tool resource cannot be refreshed.") from exc
        request = replace(
            current,
            action=tool.policy_action,
            resource=resource,
            tool=tool.name,
            tool_effect=tool.effect,
            tool_risk=tool.risk,
        )
        return _CurrentExtensionReview(
            request,
            {
                "tool": tool.name,
                "version": tool.version,
                "arguments": validated.model_dump(mode="json"),
            },
        )
    if kind == "public_command":
        # The saved policy input already names the command, its resource, and
        # the project the write lands in. Re-decide against the CURRENT
        # subject so a group the reviewer lost since the proposal counts.
        return _CurrentExtensionReview(current)
    if kind == "mcp_tool":
        from ..agents.mcp_tools import reviewed_policy_contract

        # Rejection runs nothing, so it never starts the owner's connection.
        request, contract, version_matches = reviewed_policy_contract(
            invocation,
            current.subject,
            warm=approving,
        )
        if not version_matches:
            _moot(change, approving, "The reviewed remote tool contract changed.")
        return _CurrentExtensionReview(request, contract)
    if kind == "workflow":
        from . import playbooks

        slug = str(invocation.get("playbook") or "")
        expected = str(invocation.get("definition_digest") or "")
        if not expected:
            _moot(
                change,
                approving,
                "The reviewed playbook has no content digest. Request a new review.",
            )
        definition = playbooks.get_playbook(slug)
        if expected and not playbooks.definition_digest_matches(expected, definition):
            _moot(change, approving, "The reviewed playbook changed. Request a new review.")
        project_type = str(definition.get("project_class") or slug)
        resource = replace(current.resource, project_type=project_type)
        request = replace(current, resource=resource)
        if invocation.get("workflow_kind") == "playbook_policy":
            return _CurrentExtensionReview(request)
        # The requester's own playbook.create right, decided HERE with the
        # step's own policy so both settle the same way: a DENY that arrived
        # after filing moots the proposal (403, stale on reject). Decided in
        # the executor instead, the refusal falls into the apply-failure path,
        # resets the claim, and answers 400 with the row left pending.
        # routes/api.py keeps its executor check as the last line.
        from ..extensions.policy import PolicyEffect, PolicyInput, PolicyResource
        from .policy_context import playbook_context

        domain = playbook_context(slug, definition)
        create = registry.policy_engine.decide(
            PolicyInput(
                current.subject,
                "playbook.create",
                PolicyResource(
                    "playbooks",
                    "",
                    domain.get("project_type", ""),
                    domain.get("classification", ""),
                    domain,
                ),
                "human",
            )
        )
        if create.effect == PolicyEffect.DENY or (
            create.effect == PolicyEffect.REVIEW and not invocation.get("playbook_policy_approved")
        ):
            _moot(change, approving, "The current workplace policy denies this reviewed action.")
        raw_workflow = definition.get("workflow")
        if raw_workflow is None:
            raise ValueError("the reviewed playbook no longer has a workflow")
        from ..public.workflow import WorkflowEngine, _issue_workflow_context

        engine = WorkflowEngine(registry.workflow_actions, registry.policy_engine)
        steps = engine.prepare(raw_workflow)
        context = _issue_workflow_context(
            engine,
            current.subject,
            str(invocation.get("origin") or "human"),
            project_type=project_type,
            resource_id=str(invocation.get("resource_id") or ""),
            run_id=str(invocation.get("run_id") or ""),
            values={
                **dict(invocation.get("values") or {}),
                "project_type": project_type,
            },
            approval_grants=dict(invocation.get("approval_grants") or {}),
        )
        review_key = str(invocation.get("reviewed_key") or "")
        workflow_request, decision, fingerprint = engine.current_review(
            steps,
            context,
            review_key,
        )
        return _CurrentExtensionReview(
            workflow_request,
            decision=decision,
            fingerprint=fingerprint,
        )
    return _CurrentExtensionReview(current)


def _clear_review_ping(change_id: int) -> None:
    """The review is handled - its "Review needed" ping must not keep
    nagging. Called AFTER the apply succeeds (a failed apply resets the
    proposal to pending and must keep its notification unread)."""
    from .notifications import mark_pending_change_read, mark_read_matching

    if mark_pending_change_read(change_id) == 0:
        # Rows from before 002_link_review_notifications.sql have no typed
        # link. Without this fallback, resolving one leaves its notification
        # unread forever.
        mark_read_matching(f"Review needed: #{change_id} ")


def reject_change(
    change_id: int,
    note: str = "",
    *,
    actor: str = "system",
    strong: bool = False,
    viewer: scope.Viewer = scope.NOBODY,
    reviewer_groups: tuple[str, ...] = (),
    reviewer_capabilities: tuple[str, ...] = (),
    administrator: bool = False,
    policy_registry=None,
    send_back: bool = False,
) -> dict:
    # Rejection is a durable policy verdict, settled by the same CAS approval
    # uses (_claim, UPDATE ... WHERE status = 'pending'), so two reviewers
    # cannot both settle one change.
    #
    # It does NOT hold the target row the way approve_change does: rejection
    # writes nothing to the target, so a relink landing mid-decision can only
    # record the refusal against a stale policy domain, never mutate the
    # wrong row. A send-back is the exception: its wake depends on the task's
    # delegate, so _send_back_target holds the task first. Add hold_resource
    # here if a rejection ever gains a target write.
    with db.transaction():
        return _reject_change_locked(
            change_id,
            note,
            actor=actor,
            strong=strong,
            viewer=viewer,
            reviewer_groups=reviewer_groups,
            reviewer_capabilities=reviewer_capabilities,
            administrator=administrator,
            policy_registry=policy_registry,
            send_back=send_back,
        )


def _send_back_target(change: dict, note: str) -> None:
    """Refuse a send-back that cannot run, before the verdict lands: the
    rejection and its wake commit together or not at all."""
    if change["entity"] != "task_completion" or not change["entity_id"]:
        raise ValueError(
            "Only a submitted task can go back to its agent. Reject it without sending it back."
        )
    if not note.strip():
        raise ValueError("A task goes back with a note. Write what the agent must change.")
    from . import policy_context

    # held first, as approve_change holds it: the delegate read below decides
    # the wake, and a reassignment committing between the read and the
    # enqueue would wake an agent that no longer holds the task
    policy_context.hold_resource("task", int(change["entity_id"]))
    task = db.query_one(
        "SELECT status, delegated_agent FROM tasks WHERE id = ?", (change["entity_id"],)
    )
    if (
        not task
        or task["status"] in ("done", "void")
        or task["delegated_agent"] != change["proposed_by"]
    ):
        raise ValueError(
            f"Task #{change['entity_id']} is no longer delegated to {change['proposed_by']}."
            " Reject it without sending it back."
        )


def _reject_change_locked(
    change_id: int,
    note: str = "",
    *,
    actor: str = "system",
    strong: bool = False,
    viewer: scope.Viewer = scope.NOBODY,
    reviewer_groups: tuple[str, ...] = (),
    reviewer_capabilities: tuple[str, ...] = (),
    administrator: bool = False,
    policy_registry=None,
    send_back: bool = False,
) -> dict:
    _check_reviewer(actor)
    change = db.query_one("SELECT * FROM pending_changes WHERE id = ?", (change_id,))
    if not change:
        raise db.NotFound(f"pending change #{change_id} not found")
    # a reject is a verdict too: it feeds rejection streaks and demotion, and
    # it settles a proposal against a row this caller cannot read
    _assert_judgeable(change, viewer)
    if change["status"] != "pending":
        raise ValueError(f"change #{change_id} already {change['status']}")
    if send_back:
        _send_back_target(change, note)
    # Its target is gone, so this verdict judges nothing the agent did:
    # approve_change's target-vanished branch settles the same proposal with
    # reviewed_strong = 0 for that reason.
    if _target_tier(change) == "gone":
        change["_stale_contract"] = True
    # The same bar as approving one. A rejected demotion is a declined
    # safety brake, and delegation._judged_pairs mutes the pair for 28 days.
    if change["entity"] == "authority":
        if not strong:
            raise ValueError(wording.strong_identity_required("Authority changes"))
        if not administrator:
            raise PermissionError(wording.not_administrator(actor, "reject an authority change"))
    # A rejection executes nothing, so a proposal whose policy can no longer
    # be recomputed (requester or agent deactivated, task relinked, module
    # removed) settles as stale. Raising here leaves it in the queue forever,
    # refused by Approve and Reject alike.
    from ..agents.mcp_tools import MCPServerNotReady
    from ..extensions.registry import DirectoryUnavailable

    _check_personal_mcp_judge(change, actor, reviewer_groups, reviewer_capabilities, strong)
    try:
        with db.savepoint():
            _revalidate_policy(
                change,
                policy_registry,
                reviewer_groups,
                reviewer_capabilities,
                approving=False,
            )
    except (DirectoryUnavailable, MCPServerNotReady):
        # Nothing is gone: the directory or the owner's MCP server cannot
        # answer right now, so the stored requirement holds. Clearing it lets
        # anyone reject gated work while either one is down.
        change["_stale_contract"] = True
    except (KeyError, TypeError, ValueError, PermissionError, PublicError):
        change["approver_groups"] = "[]"
        change["approver_capabilities"] = "[]"
        change["_stale_contract"] = True
    try:
        qualifications: dict[str, Any] = _check_policy_approver(
            change,
            reviewer_groups,
            reviewer_capabilities,
        )
    except PermissionError:
        if not _withdraws(change, actor, strong):
            raise
        qualifications = {"withdrawn_by_owner": True}
    if change.get("_stale_contract"):
        qualifications["stale_contract"] = True
    # symmetric with approve: a non-sponsor reject feeds rejection streaks
    # (demotion input), so it needs the same reason-on-record
    sponsor = _sponsor_override(change, actor, note)
    # A stale verdict judged a contract that can no longer run, not the
    # agent's work, so it must not count toward a demotion streak
    # (delegation.trust_scores counts reviewed_strong rows). approve_change's
    # auto-rejections clear it for the same reason.
    from ..identity_names import fold_identity

    counts = (
        strong
        and not change.get("_stale_contract")
        # an owner withdrawing a request they may no longer approve judged
        # the requirement, not the agent's work
        and not qualifications.get("withdrawn_by_owner")
        # nor does an owner dropping their own personal MCP call: counted,
        # it would depend on whether this process holds the connection (a
        # cold one marks the rejection stale)
        and fold_identity(_personal_mcp_owner(change)) != fold_identity(actor)
    )
    _claim(change_id, "rejected", note, actor, counts, override=bool(sponsor))
    db.execute(
        "UPDATE pending_changes SET reviewer_qualifications = ? WHERE id = ?",
        (json.dumps(qualifications), change_id),
    )
    if any(change["entity"] == entity for entity, _action in lexicon.REVIEW_ONLY):
        db.execute(
            "UPDATE extension_review_invocations SET status = 'rejected', executed_at = ?"
            " WHERE change_id = ?",
            (db.now(), change_id),
        )
    db.log_activity(
        actor,
        "reject_change",
        f"#{change_id}"
        + (f" (rejected for {sponsor})" if sponsor else "")
        + (" (sent back)" if send_back else ""),
    )
    _clear_review_ping(change_id)
    if not send_back:
        return {"id": change_id, "status": "rejected"}
    from . import agent_wakeups

    # an explicit human request for one more turn (docs/AGENT-WAKEUPS.md,
    # Non-goals): a rejection alone never wakes the agent
    agent_wakeups.enqueue(change["proposed_by"], int(change["entity_id"]), requested_by=actor)
    return {"id": change_id, "status": "rejected", "sent_back": True}


_DIFF_TABLES = {
    "task": "tasks",
    "milestone": "milestones",
    "engagement": "engagements",
    "promise": "promises",
    "promise_edit": "promises",
    "promise_settle": "promises",
    "blocker": "blockers",
    "blocker_edit": "blockers",
    "question": "questions",
    "decision": "decisions",
    "note_edit": "notes",
    "note_delete": "notes",
    "document_edit": "artifacts",
    "event_edit": "events",
    "event_cancel": "events",
    "intake_edit": "intake_requests",
    "memory_forget": "memories",
}

# What table an entity's proposal TARGETS. A superset of _DIFF_TABLES, which
# answers a narrower question (what can be rendered as a before/after) and so
# omits the two entities whose payload is not a column set: task_completion
# carries a free-text work summary, question_assign carries an assignee.
# _readable needs the TARGET: read off _DIFF_TABLES, both of those bypass the
# tier check entirely, and every reader sees a crew task's acceptance payload
# in the review queue, on the dashboard, and in the stats.
_TARGET_TABLE = {
    **_DIFF_TABLES,
    # updates _DIFF_TABLES cannot render (their payload is not a column set)
    "task_completion": "tasks",
    "question_assign": "questions",
    # every CREATE. These have no target row yet, so _DIFF_TABLES never needed
    # them - but the tier the row WOULD take is in the payload, and without an
    # entry here _readable has nothing to look up and keeps the proposal, body
    # and all, for every reader.
    "task": "tasks",
    "milestone": "milestones",
    "question": "questions",
    "decision": "decisions",
    "document": "artifacts",
    "standup": "standups",
    "note": "notes",
    "event": "events",
    "blocker": "blockers",
    "engagement": "engagements",
    "intake": "intake_requests",
    "lesson": "lessons",
    "promise": "promises",
    "memory": "memories",
    "absence": "absences",
    "delegation": "tasks",
    # after approval result_id is the comment's own id, so the comment's tier
    # governs, never "tasks": that would read task #<comment id>
    "comment": "comments",
}

# A CREATE whose subject is a row that ALREADY EXISTS names it in the payload.
# `delegation` is the case: delegate_task(task_id=...) changes a task that has
# its own tier, so there is nothing to declare in the payload and nothing in
# `entity_id`, which propose_change only requires for updates. Without this
# map such a proposal is shown to every reader AND judgeable by them - a
# non-member can approve a delegation of a crew task they cannot see.
#
# Each value lists (table, payload key) pairs, and the first key the payload
# carries wins: a comment names exactly one of three parents, and a pending
# reply takes its parent's tier, so a non-member neither reads nor approves it.
_CREATE_PARENT = {
    "delegation": (("tasks", "task_id"),),
    "comment": (("tasks", "task_id"), ("decisions", "decision_id"), ("blockers", "blocker_id")),
}


def _create_parent(entity: str, payload: dict) -> tuple[str, object]:
    """The table and id of the row a create names, or ("", None)."""
    for table, key in _CREATE_PARENT.get(entity, ()):
        if payload.get(key):
            return table, payload[key]
    return "", None


# Entities that address no scoped row at all, and why. Kept as an explicit
# list rather than an absence, so tests/test_review.py can prove _registry
# gained nothing that silently skips the tier check.
_UNTARGETED = {
    "playbook": "instantiates a whole engagement tree, no single target row",
    "weekly_plan": "commits a set of task ids, each already tier-checked on its own",
    "authority": "an agent's permission matrix, which carries no tier",
}

# columns worth showing a reviewer when a proposal would DESTROY the row -
# an empty payload must never mean an uninformed verdict
_DESTRUCTIVE_VIEW = {
    "note_delete": ("topic", "content"),
    "memory_forget": ("topic", "content", "user"),
    "event_cancel": ("title", "starts_at", "attendees"),
}


def change_target(change_id: int) -> tuple[str, int]:
    """The entity and row a pending change edits, or ("", 0) for a create.
    routes/api.py judges the reviewer's own reach on that row before a
    verdict: the list and the diff withheld a denied project's proposal, and
    the verdict still applied it."""
    change = db.query_one(
        "SELECT entity, entity_id FROM pending_changes WHERE id = ?", (change_id,)
    )
    if not change:
        raise db.NotFound(f"pending change #{change_id} not found")
    return str(change["entity"]), int(change["entity_id"] or 0)


def change_diff(
    change_id: int,
    viewer: scope.Viewer = scope.NOBODY,
    *,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
    allow_unclassified: bool = True,
) -> dict:
    """Before/after view for update proposals: current row values for exactly
    the fields the payload would change.

    `resource_filter` is the workplace decision GET /api/review applies to the
    queue (filter_policy_resources): a proposal the list withholds answers
    `diff: None` here too, or the diff route hands a denied reader the target
    row's current title and body.

    Filtered on the TARGET row, not on the proposal. `pending_changes` carries
    no tier of its own (scope.UNSCOPED) and this endpoint is CurrentUser, so
    an unfiltered read here handed any reader the current body of a private
    note or memory verbatim - _DESTRUCTIVE_VIEW renders `content` and `topic`
    for exactly the two entities whose deletion always files a proposal.
    A reader who cannot see the row gets no diff at all: the proposed half is
    the payload, which for an edit holds the new body.
    """
    change = db.query_one("SELECT * FROM pending_changes WHERE id = ?", (change_id,))
    if not change:
        raise db.NotFound(f"pending change #{change_id} not found")
    _assert_judgeable(change, viewer)
    if resource_filter is not None and not filter_policy_resources(
        [dict(change)], resource_filter, allow_unclassified=allow_unclassified, viewer=viewer
    ):
        return {"id": change_id, "diff": None}
    table = _DIFF_TABLES.get(change["entity"])
    if change["action"] != "update" or not table or not change["entity_id"]:
        return {"id": change_id, "diff": None}
    frag, fp = scope.visible_filter(viewer, table) if table in scope.CLASSIFIED else ("1 = 1", [])
    row = db.query_one(
        f"SELECT * FROM {table} WHERE id = ? AND {frag}",  # noqa: S608 - table from constant map, and scope.visible_filter emits only bound marks
        (change["entity_id"], *fp),
    )
    if not row:
        return {"id": change_id, "diff": None}
    payload = json.loads(change["payload"])
    if change["entity"] == "document_edit":
        # artifacts has no `old` or `new` column, so the generic field diff
        # shows a lone dash beside the new text. The row filter above already ran,
        # so only a reader of the document sees its lines.
        from .documents import proposal_diff

        return {"id": change_id, "diff": proposal_diff(int(change["entity_id"]), payload)}
    if table == "events":
        # an event stores its times in naive UTC, and a proposal carries them
        # as typed, on the team clock (schedule._canon). Shown raw, the two
        # columns differ by the zone offset, and a one-hour move reads as a
        # move of several hours
        row = {**row, **{k: db.local_wall(row[k]) for k in ("starts_at", "ends_at") if row.get(k)}}
    doomed = _DESTRUCTIVE_VIEW.get(change["entity"])
    if doomed:
        # deletion diff: show what would be destroyed; proposed side is empty
        current = {k: (row.get(k) if row else None) for k in doomed}
        return {
            "id": change_id,
            "diff": {"current": current, "proposed": dict.fromkeys(doomed, "")},
        }
    current = {k: (row.get(k) if row else None) for k in payload}
    return {"id": change_id, "diff": {"current": current, "proposed": payload}}


def mark_seen(
    ids: list[int],
    *,
    actor: str = "system",
    viewer: scope.Viewer = scope.NOBODY,
) -> dict:
    """The review UI calls this when a human loads pending proposals -
    first-seen (claim_at) starts the active-review clock, so review burden
    can be measured as seen→verdict instead of created→verdict (which is
    dominated by queue wait, not human effort)."""
    del actor
    batch = ids[:200]
    if not batch:
        return {"seen": 0}
    marks = ", ".join("?" for _ in batch)
    rows = db.query(
        f"SELECT * FROM pending_changes WHERE id IN ({marks}) AND status = 'pending'",  # noqa: S608 - placeholders built above
        tuple(batch),
    )
    readable = [int(row["id"]) for row in _readable(rows, viewer)]
    if not readable:
        return {"seen": 0}
    readable_marks = ", ".join("?" for _ in readable)
    n = db.execute_rowcount(
        f"UPDATE pending_changes SET claim_at = ?"  # noqa: S608 - placeholders built above
        f" WHERE id IN ({readable_marks}) AND status = 'pending' AND claim_at IS NULL",
        (db.now(), *readable),
    )
    return {"seen": n}


# rows per query: the check pages through every pending row, and one
# unbounded read would hold the whole queue in memory
_STRANDED_PAGE = 500


def stranded_proposals(auth_mode: str = "") -> list[dict]:
    """Every pending proposal that no active person can settle.

    Reports only. Readability uses the rule _assert_judgeable applies, for
    every active person as a strong viewer. It cannot see IdP groups, which
    exist only in a sign-in, so approver groups alone never make a proposal
    stranded here. The result carries no summary or payload: a private
    proposal's words stay with its owner."""
    from ..routes.deps import administrator_possible
    from .users import is_agent, list_users

    viewers = [scope.Viewer(u["name"], True) for u in list_users() if not is_agent(u["name"])]
    no_admin = not administrator_possible(auth_mode or config.AUTH_MODE)
    stranded = []
    last = 0
    while batch := db.query(
        "SELECT * FROM pending_changes WHERE status = 'pending' AND id > ? ORDER BY id LIMIT ?",
        (last, _STRANDED_PAGE),
    ):
        last = batch[-1]["id"]
        for change in batch:
            reason = ""
            if change["entity"] == "authority" and no_admin:
                reason = (
                    "Only an administrator can approve or reject it, and no active"
                    " administrator exists. Name an active person in SKEIN_ADMINS."
                )
            elif (tier := _governing_tier(change)) == "gone":
                # _readable drops a deleted target from every queue. A private
                # review of one stays with its owner (_private_review_tier).
                reason = (
                    "The record it changes was deleted, so it cannot apply."
                    f" Reject it with POST /api/review/{change['id']}/reject."
                )
            elif isinstance(tier, tuple) and not any(
                scope.can_read(tier[0], tier[1], viewer, tier[2]) for viewer in viewers
            ):
                reason = (
                    "No active person can read it. Reactivate the person it belongs"
                    " to, or add a member to its crew."
                )
            if reason:
                stranded.append(
                    {
                        "id": change["id"],
                        "entity": change["entity"],
                        "action": change["action"],
                        "created_at": change["created_at"],
                        "reason": reason,
                    }
                )
    return stranded


def review_stats(viewer: scope.Viewer = scope.NOBODY, *, admin: bool = False) -> dict:
    """The review inbox as a flywheel: every verdict is a labeled example.
    These stats show which proposal types earn trust and which waste reviewer
    time - the input to authority-matrix decisions."""
    by_entity = db.query(
        "SELECT entity,"
        " COUNT(*) AS proposed,"
        " COUNT(*) FILTER (WHERE status = 'approved') AS approved,"
        " COUNT(*) FILTER (WHERE status = 'rejected') AS rejected,"
        " COUNT(*) FILTER (WHERE status = 'pending') AS pending,"
        " ROUND(AVG(CASE WHEN reviewed_at IS NOT NULL THEN"
        " (EXTRACT(epoch FROM reviewed_at::timestamptz - created_at::timestamptz) / 86400.0) * 24 END)::numeric, 1)"
        " AS avg_review_hours"
        " FROM pending_changes GROUP BY entity ORDER BY proposed DESC"
    )
    by_proposer = db.query(
        "SELECT proposed_by,"
        " COUNT(*) AS proposed,"
        " COUNT(*) FILTER (WHERE status = 'approved') AS approved,"
        " COUNT(*) FILTER (WHERE status = 'rejected') AS rejected"
        " FROM pending_changes GROUP BY proposed_by ORDER BY proposed DESC"
    )
    from . import users

    # people out, everything else in - NOT `is_agent`, which drops the system
    # actors as well: review_authority files every promotion under `scheduler`,
    # which owns no users row, so the whole authority entity disappears from
    # this table. Another person's `<name>-mcp` is left out on purpose, so
    # this table counts fewer rows than by_entity above: its verdicts are
    # that person's judgment (users.person_agent_visible).
    by_proposer = [
        row
        for row in by_proposer
        if not users.is_human(row["proposed_by"])
        and users.person_agent_visible(row["proposed_by"], viewer.name, admin=admin)
    ]
    # the only list here that carries row TEXT. The aggregates above count
    # rows per entity and per proposer, which discloses nothing; `summary` is
    # built by the producer out of the target row's own title, so a rejected
    # proposal against a crew note republished it to the whole roster.
    rejection_reasons = _readable(
        db.query(
            "SELECT entity, entity_id, summary, review_note, reviewed_by, proposed_by,"
            " payload, result_id, review_visibility, review_crew_id, review_owner"
            " FROM pending_changes"
            " WHERE status = 'rejected' AND review_note != '' ORDER BY id DESC LIMIT 20"
        ),
        viewer,
    )
    rejection_reasons = settled_visible(rejection_reasons, viewer.name, admin=admin)
    minutes = sorted(
        r["m"]
        for r in db.query(
            "SELECT (EXTRACT(epoch FROM reviewed_at::timestamptz - claim_at::timestamptz) / 86400.0) * 24 * 60 AS m"
            " FROM pending_changes WHERE reviewed_at IS NOT NULL AND claim_at IS NOT NULL"
        )
        if r["m"] is not None
    )
    # stats.median, never an inline copy: two copies of one median drift apart
    from . import stats

    n = len(minutes)
    median = stats.median(minutes)
    return {
        "by_entity": by_entity,
        "by_proposer": by_proposer,
        "recent_rejections": rejection_reasons,
        # medians over means (docs/INSIGHTS.md contract)
        "active_review_minutes": {"median": median, "n": n},
    }


def season_readout(viewer: str = "", *, admin: bool = False) -> dict:
    """The agent pillar's season, as one read.

    The posture note's exit trigger (docs/ROADMAP.md) ends the dogfooding
    season with a decision it calls "a read, not a debate": if the trust
    rows, promotions, and delegations still read zero, the agent surface
    narrows.

    Counts only, never row text, so no visibility tier applies - the same
    line review_stats draws for its aggregates.

    The exit trigger reads HAND work. A routine's acceptances repeat one
    piece of work every week, and a season of "nothing due" approvals would
    read healthy by repetition alone, so verdicts, proposals, delegations
    and each agent's counts are hand-only, and `routine` carries the rest
    (docs/intent/routines.md D11). Verdict counts split by
    reviewed_strong because only strong-identity verdicts count toward a
    promotion streak: a season of weak verdicts reads as flow here while
    the trust page honestly shows none, and both must be visible at once.
    """
    from .delegation import ROUTINE_JOIN
    from .pulse import season as pulse_season
    from .users import is_human, person_agent_visible

    s = pulse_season()
    since = s["start_ts"]
    # hand and routine counts from one join, the one trust_scores reads, so
    # the season and the trust rows cannot disagree about which is which
    verdicts = (
        db.query_one(
            "SELECT COUNT(*) FILTER (WHERE rt.routine_id IS NULL) AS settled,"  # noqa: S608 - ROUTINE_JOIN is a module constant
            " COUNT(*) FILTER (WHERE p.status = 'approved' AND rt.routine_id IS NULL) AS approved,"
            " COUNT(*) FILTER (WHERE p.status = 'rejected' AND rt.routine_id IS NULL) AS rejected,"
            " COUNT(*) FILTER (WHERE p.reviewed_strong = 1 AND rt.routine_id IS NULL) AS strong,"
            " COUNT(*) FILTER (WHERE rt.routine_id IS NOT NULL) AS routine_settled,"
            " COUNT(*) FILTER (WHERE p.status = 'approved' AND rt.routine_id IS NOT NULL)"
            " AS routine_approved,"
            " COUNT(*) FILTER (WHERE p.status = 'rejected' AND rt.routine_id IS NOT NULL)"
            " AS routine_rejected"
            f" FROM pending_changes p {ROUTINE_JOIN} WHERE p.reviewed_at >= ?",
            (since,),
        )
        or {}
    )
    proposed = (
        db.query_one(
            "SELECT COUNT(*) FILTER (WHERE rt.routine_id IS NULL) AS hand,"  # noqa: S608 - ROUTINE_JOIN is a module constant
            " COUNT(*) FILTER (WHERE rt.routine_id IS NOT NULL) AS routine"
            f" FROM pending_changes p {ROUTINE_JOIN} WHERE p.created_at >= ?",
            (since,),
        )
        or {}
    )
    authority = db.query(
        "SELECT agent, entity, level FROM agent_authority WHERE updated_at >= ?"
        " ORDER BY updated_at DESC",
        (since,),
    )
    # A ledger row has no task column, so the split reads the id the detail
    # starts with (delegation.delegate_task writes "#<task> -> <agent> ...").
    # Ledger rows never change, and hand plus routine equals every
    # delegate_task row in the window.
    started = (
        db.query_one(
            "SELECT COUNT(*) FILTER (WHERE t.routine_id IS NULL) AS hand,"
            " COUNT(*) FILTER (WHERE t.routine_id IS NOT NULL) AS routine"
            " FROM activity a"
            " LEFT JOIN tasks t ON t.id = substring(a.detail FROM '^#([0-9]+) ')::bigint"
            " WHERE a.action = 'delegate_task' AND a.created_at >= ?",
            (since,),
        )
        or {}
    )
    accepted = (
        db.query_one(
            "SELECT COUNT(*) FILTER (WHERE routine_id IS NULL) AS hand,"
            " COUNT(*) FILTER (WHERE routine_id IS NOT NULL) AS routine"
            " FROM tasks WHERE delegated_agent != ''"
            " AND status = 'done' AND completed_at >= ?",
            (since,),
        )
        or {}
    )
    by_agent = [
        r
        for r in db.query(
            "SELECT p.proposed_by,"  # noqa: S608 - ROUTINE_JOIN is a module constant
            " COUNT(*) FILTER (WHERE rt.routine_id IS NULL) AS proposed,"
            " COUNT(*) FILTER (WHERE p.status = 'approved' AND rt.routine_id IS NULL) AS approved,"
            " COUNT(*) FILTER (WHERE p.status = 'rejected' AND rt.routine_id IS NULL) AS rejected,"
            " COUNT(*) FILTER (WHERE p.status = 'pending' AND rt.routine_id IS NULL) AS pending,"
            " COUNT(*) FILTER (WHERE rt.routine_id IS NOT NULL) AS routine"
            f" FROM pending_changes p {ROUTINE_JOIN} WHERE p.created_at >= ?"
            " GROUP BY p.proposed_by ORDER BY proposed DESC",
            (since,),
        )
        # people out, system actors in - review_stats states why is_agent
        # would be the wrong filter here
        if not is_human(r["proposed_by"])
        and person_agent_visible(r["proposed_by"], viewer, admin=admin)
    ]
    return {
        "season": s["label"],
        "days_left": s["days_left"],
        "verdicts": {k: verdicts.get(k, 0) for k in ("settled", "approved", "rejected", "strong")},
        "proposals": proposed.get("hand", 0),
        "authority_changes": authority,
        "delegations": {
            "started": started.get("hand", 0),
            "accepted": accepted.get("hand", 0),
        },
        "by_agent": by_agent,
        "routine": {
            "verdicts": {
                "settled": verdicts.get("routine_settled", 0),
                "approved": verdicts.get("routine_approved", 0),
                "rejected": verdicts.get("routine_rejected", 0),
            },
            "proposals": proposed.get("routine", 0),
            "delegations": {
                "started": started.get("routine", 0),
                "accepted": accepted.get("routine", 0),
            },
        },
    }


def _declared_tier(table: str, payload: dict) -> tuple[str, int | None, str]:
    """The tier a create WOULD land at, read from its payload.

    The author is the table's own author column (scope.CLASSIFIED), not a
    fixed `author` key: memories' is `user`, and an addressed memory reaches
    its addressee alone on every surface (search.visible_hits), its proposal
    included. Absent tier means workspace, the tier the create lands at.
    """
    crew = payload.get("crew_id")
    return _addressed(
        table,
        (
            str(payload.get("visibility") or scope.WORKSPACE),
            crew if isinstance(crew, int) else None,
            str(payload.get(scope.CLASSIFIED.get(table, "author")) or ""),
        ),
    )


def _addressed(table: str, tier: tuple[str, int | None, str]) -> tuple[str, int | None, str]:
    """A memory addressed to one person is that person's alone, whatever the
    row's tier says (services/search.py::visible_hits holds the same rule).

    A memory addressed to an agent (the MCP server over stdio addresses the
    agent itself) keeps its tier: no person could read, so none could judge,
    its proposal."""
    if table == "memories" and tier[2]:
        from .users import is_agent

        if not is_agent(tier[2]):
            return (scope.PRIVATE, None, tier[2])
    return tier


def _governing_tier(change: dict) -> tuple[str, int | None, str] | str | None:
    """The tier that decides who may see or judge one proposal.

    Returns `(visibility, crew_id, author)`, the string "gone" when the row it
    addresses has been deleted, or None when it addresses no scoped row at all
    (weekly_plan, authority, playbook).

    ONE resolver for `_readable` and `_assert_judgeable`: with one each, the
    two can disagree, and the list hides a create that the verdict endpoints
    apply. A proposal that is invisible must not be approvable, and the only
    way to keep that true is for both to ask the same question.

    Four sources, in order: the row `entity_id` names (updates), the row an
    approved create made (`result_id`), the row the payload names
    (_CREATE_PARENT), then the tier the payload declares. Resolved by the
    payload alone, an approved create keeps its body readable in the approved
    list after the row it made is deleted.
    """
    if str(change.get("review_visibility") or scope.WORKSPACE) != scope.WORKSPACE:
        return _private_review_tier(change)
    if any(change["entity"] == entity for entity, _action in lexicon.REVIEW_ONLY):
        return (
            str(change.get("review_visibility") or scope.WORKSPACE),
            change.get("review_crew_id"),
            str(change.get("review_owner") or change.get("requested_by") or ""),
        )
    return _target_tier(change)


def _private_review_tier(change: dict) -> tuple[str, int | None, str]:
    """The review tier of a proposal reviewed below the workspace tier, AND
    the row it changes: its owner judges it only while they can read that
    row. A private review alone let a person in no crew approve, by id, their
    agent's edit to a crew note (the apply runs as the agent, which
    assert_editable lets work a crew row). An owner who cannot read the row
    leaves nobody who may judge it: the empty author reads as no reader
    (scope.can_read)."""
    review = (
        str(change["review_visibility"]),
        change.get("review_crew_id"),
        str(change.get("review_owner") or change.get("requested_by") or ""),
    )
    if review[0] == scope.PRIVATE and change.get("entity_id"):
        target = _target_tier(change)
        if isinstance(target, tuple) and not scope.can_read(
            target[0], target[1], scope.Viewer(review[2], True), target[2]
        ):
            return (scope.PRIVATE, None, "")
    return review


def _target_tier(change: dict) -> tuple[str, int | None, str] | str | None:
    table = _TARGET_TABLE.get(change["entity"])
    if table not in scope.CLASSIFIED:
        return None
    try:
        # indexed, not .get(): a reader that selected neither column resolved
        # every create as workspace and published it (_readable's callers)
        payload = json.loads(change["payload"]) if change["payload"] else {}
    except (TypeError, ValueError):
        payload = {}

    row_id = change["entity_id"] or change["result_id"]
    if not row_id and change["entity"] in _CREATE_PARENT:
        parent_table, row_id = _create_parent(change["entity"], payload)
        table = parent_table or table
    if row_id:
        author = scope.CLASSIFIED[table]
        row = db.query_one(
            f'SELECT visibility, crew_id, "{author}" AS author FROM {table} WHERE id = ?',  # noqa: S608 - table and column from constant maps; quoted because memories' `user` is CURRENT_USER unquoted
            (row_id,),
        )
        return (
            _addressed(table, (row["visibility"], row["crew_id"], row["author"] or ""))
            if row
            else "gone"
        )

    # a create with no parent row: the tier it WOULD land at is declared here.
    # Absent because the caller chose none, and absent because the caller never
    # selected the payload column - both mean workspace, and neither can
    # disclose a body the reader is not already being shown.
    return _declared_tier(table, payload)


def _governing_tiers(rows: list[dict]) -> list[tuple[str, int | None, str] | str | None]:
    """Resolve target tiers in one query per table for a collection read."""
    resolved: dict[int, tuple[str, int | None, str] | str | None] = {}
    waiting: dict[tuple[str, int], list[int]] = {}
    for index, change in enumerate(rows):
        if str(change.get("review_visibility") or scope.WORKSPACE) != scope.WORKSPACE:
            # one row at a time: private reviews are the requester's own few
            resolved[index] = _private_review_tier(change)
            continue
        if any(change["entity"] == entity for entity, _action in lexicon.REVIEW_ONLY):
            resolved[index] = (
                str(change.get("review_visibility") or scope.WORKSPACE),
                change.get("review_crew_id"),
                str(change.get("review_owner") or change.get("requested_by") or ""),
            )
            continue
        table = _TARGET_TABLE.get(change["entity"])
        if table not in scope.CLASSIFIED:
            resolved[index] = None
            continue
        try:
            # indexed, not .get(): see _governing_tier
            payload = json.loads(change["payload"]) if change["payload"] else {}
        except (TypeError, ValueError):
            payload = {}
        row_id = change["entity_id"] or change["result_id"]
        if not row_id and change["entity"] in _CREATE_PARENT:
            parent_table, row_id = _create_parent(change["entity"], payload)
            table = parent_table or table
        if row_id:
            waiting.setdefault((table, int(row_id)), []).append(index)
            continue
        resolved[index] = _declared_tier(table, payload)

    by_table: dict[str, set[int]] = {}
    for table, row_id in waiting:
        by_table.setdefault(table, set()).add(row_id)
    found: dict[tuple[str, int], tuple[str, int | None, str]] = {}
    for table, ids in by_table.items():
        marks = ", ".join("?" for _ in ids)
        author = scope.CLASSIFIED[table]
        for row in db.query(
            f'SELECT id, visibility, crew_id, "{author}" AS author FROM {table}'  # noqa: S608 - table and column come from constant maps; quoted because memories' `user` is CURRENT_USER unquoted
            f" WHERE id IN ({marks})",
            tuple(ids),
        ):
            found[(table, int(row["id"]))] = _addressed(
                table, (row["visibility"], row["crew_id"], row["author"] or "")
            )
    for waiting_key, indexes in waiting.items():
        tier: tuple[str, int | None, str] | str = found.get(waiting_key, "gone")
        for index in indexes:
            resolved[index] = tier
    return [resolved[index] for index in range(len(rows))]


def settled_visible(rows: list[dict], reader: str, *, admin: bool = False) -> list[dict]:
    """Drop the settled rows whose verdict is a judgment of a person the
    reader may not see.

    A person's own proposal (bulk ingest files them): its verdict and the
    reviewer's note belong to the proposer and the reviewer, and a rejected
    one was never shared. Another person's
    `<name>-mcp` agent: users.person_agent_visible. An agent's verdicts stay
    team-visible, the record trust grows from. Rows must carry proposed_by
    and reviewed_by."""
    from .users import fold, person_agent_visible

    humans = {fold(r["name"]) for r in db.query("SELECT name FROM users WHERE kind = 'human'")}
    out = []
    for row in rows:
        proposer = str(row["proposed_by"] or "")
        if fold(proposer) in humans and reader not in (proposer, row["reviewed_by"]):
            continue
        if not person_agent_visible(proposer, reader, admin=admin):
            continue
        out.append(row)
    return out


def _readable(rows: list[dict], viewer: scope.Viewer) -> list[dict]:
    """Drop proposals whose target row the viewer may not read.

    `pending_changes` carries no tier of its own (scope.UNSCOPED) and this
    list returns the whole row - `payload` parsed, and a `summary` that four
    producers build out of the row's own text (delegation.submit_completion,
    tools/collab.py::delete_note, tools/memory.py::forget_memory,
    tools/schedule.py::cancel_event). Served unfiltered to every CurrentUser,
    the review queue is a full-text mirror of every scoped row somebody
    proposed a change to.

    Dropped, not blanked: a reviewer who cannot read the row cannot judge the
    change, so a redacted entry is a verdict taken blind. The crew keeps
    seeing its own.

    An entity with no tier at all (weekly_plan, authority, playbook) stays -
    those carry no row to be scoped by, and defaulting them out would empty
    the queue the whole review flow runs on.

    Eight readers quote `summary` or `payload` out of this table and each has
    to call this explicitly - GET /api/review, briefing.my_day,
    delegation.agent_inbox, review_stats, the handoff, the week-close ritual,
    and the two insights rules that write into findings.receipt. They do not
    arrive here on their own.
    """
    out = []
    for r, tier in zip(rows, _governing_tiers(rows), strict=True):
        if tier is None:
            # no scoped row to be judged by (weekly_plan, authority, playbook).
            # Keeping these is what makes the queue usable at all.
            out.append(r)
        elif not isinstance(tier, tuple):
            # "gone": the target row is DELETED. We cannot prove the viewer
            # could read it and the summary still quotes it, so this fails
            # closed - anything else makes deleting the row the way to
            # publish it.
            continue
        elif scope.can_read(tier[0], tier[1], viewer, tier[2]):
            out.append(r)
    return out


def filter_policy_resources(
    rows: list[dict],
    resource_filter,
    *,
    allow_unclassified: bool,
    viewer: scope.Viewer | None,
) -> list[dict]:
    """Filter static review text by saved and current target policy context."""
    from . import policy_context as domain_policy

    resources = [(str(row.get("entity") or ""), int(row.get("entity_id") or 0)) for row in rows]
    saved_resources: list[tuple[str, int, dict[str, str]] | None] = []
    for row in rows:
        try:
            saved = json.loads(str(row.get("policy_context") or "{}"))
        except (TypeError, ValueError):
            saved = {}
        policy_input = saved.get("input") if isinstance(saved, dict) else None
        resource = policy_input.get("resource") if isinstance(policy_input, dict) else None
        if not isinstance(resource, dict) or not str(resource.get("type") or ""):
            saved_resources.append(None)
            continue
        saved_entity = str(resource["type"])
        try:
            saved_id = int(resource.get("id") or 0)
        except (TypeError, ValueError):
            saved_id = 0
        raw_attributes = resource.get("attributes")
        attributes = dict(raw_attributes) if isinstance(raw_attributes, dict) else {}
        attributes.update(
            project_type=str(resource.get("project_type") or ""),
            classification=str(resource.get("classification") or ""),
        )
        saved_resources.append((saved_entity, saved_id, attributes))

    supported = {
        resource
        for resource in resources
        if resource[1] > 0 and domain_policy.supports_resource(resource[0])
    }
    supported.update(
        (entity, entity_id)
        for saved_resource in saved_resources
        if saved_resource is not None
        for entity, entity_id, _attributes in (saved_resource,)
        if entity_id > 0 and domain_policy.supports_resource(entity)
    )
    current = (
        {resource: domain_policy.existing(resource[0], resource[1]) for resource in supported}
        if viewer is None
        else domain_policy.resource_contexts(list(supported), viewer)
    )
    result: list[dict] = []
    for row, (entity, entity_id), saved_resource in zip(
        rows, resources, saved_resources, strict=True
    ):
        if entity_id > 0 and domain_policy.supports_resource(entity):
            current_attributes = current.get((entity, entity_id))
            if not current_attributes or not resource_filter(entity, entity_id, current_attributes):
                continue

        if saved_resource is not None:
            saved_entity, saved_id, saved_attributes = saved_resource
            if saved_id > 0 and domain_policy.supports_resource(saved_entity):
                current_saved = current.get((saved_entity, saved_id))
                if not current_saved:
                    continue
                if str(current_saved.get("relationship_conflict") or "").lower() == "true":
                    continue
                if not resource_filter(saved_entity, saved_id, current_saved):
                    continue
            if not resource_filter(saved_entity, saved_id, saved_attributes):
                continue
        elif not allow_unclassified:
            continue
        result.append({key: value for key, value in row.items() if key != "policy_context"})
    return result


REVIEW_PAGE_LIMIT = 50
_REVIEW_SCAN_BATCH = 200


def pending_changes_by_ids(
    proposal_ids: set[int],
    viewer: scope.Viewer = scope.NOBODY,
    *,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
    allow_unclassified: bool = True,
) -> list[dict]:
    """Return current pending proposals that this viewer can open."""
    ids = sorted(value for value in proposal_ids if value > 0)
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    rows = db.query(
        f"SELECT * FROM pending_changes WHERE status = 'pending' AND id IN ({marks})"  # noqa: S608 -- controlled marks
        " ORDER BY id",
        tuple(ids),
    )
    readable = _readable(rows, viewer)
    if resource_filter is None:
        return readable
    return filter_policy_resources(
        readable,
        resource_filter,
        allow_unclassified=allow_unclassified,
        viewer=viewer,
    )


def pending_changes_page(
    viewer: scope.Viewer = scope.NOBODY,
    *,
    after: int = 0,
    limit: int = REVIEW_PAGE_LIMIT,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
    allow_unclassified: bool = True,
) -> list[dict]:
    """Oldest readable pending proposals after one stable id cursor."""
    if after < 0:
        raise ValueError("after must be zero or a positive proposal id")
    if limit < 1 or limit > _REVIEW_SCAN_BATCH:
        raise ValueError(f"limit must be between 1 and {_REVIEW_SCAN_BATCH}")
    visible: list[dict] = []
    scan_after = after
    while len(visible) < limit:
        rows = db.query(
            "SELECT * FROM pending_changes WHERE status = 'pending' AND id > ? ORDER BY id LIMIT ?",
            (scan_after, _REVIEW_SCAN_BATCH),
        )
        if not rows:
            break
        readable = _readable(rows, viewer)
        if resource_filter is not None:
            readable = filter_policy_resources(
                readable,
                resource_filter,
                allow_unclassified=allow_unclassified,
                viewer=viewer,
            )
        visible.extend(readable)
        scan_after = int(rows[-1]["id"])
        if len(rows) < _REVIEW_SCAN_BATCH:
            break
    return visible[:limit]


def pending_changes_summary(
    viewer: scope.Viewer = scope.NOBODY,
    *,
    limit: int = REVIEW_PAGE_LIMIT,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
    allow_unclassified: bool = True,
) -> tuple[list[dict], int]:
    """The first visible page and exact total from one queue scan.

    shortcut: the total is exact, so the scan reads and policy-filters EVERY
    pending row and its cost grows with queue depth, on the two hottest polled
    endpoints (`/api/attention`, `/api/briefing`), if a deployment files
    pending rows faster than they are judged, cache the count per (viewer,
    queue head) rather than trading it for an approximation. Exactness is the
    point: services/briefing.py::attention_count must equal what My Day
    prints, and an estimate makes the badge lie."""
    first: list[dict] = []
    total = 0
    scan_after = 0
    while True:
        rows = db.query(
            "SELECT * FROM pending_changes WHERE status = 'pending' AND id > ? ORDER BY id LIMIT ?",
            (scan_after, _REVIEW_SCAN_BATCH),
        )
        if not rows:
            return first, total
        visible = _readable(rows, viewer)
        if resource_filter is not None:
            visible = filter_policy_resources(
                visible,
                resource_filter,
                allow_unclassified=allow_unclassified,
                viewer=viewer,
            )
        total += len(visible)
        if len(first) < limit:
            first.extend(visible[: limit - len(first)])
        if len(rows) < _REVIEW_SCAN_BATCH:
            return first, total
        scan_after = int(rows[-1]["id"])


def _settled_changes_page(
    status: str,
    viewer: scope.Viewer,
    limit: int,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None,
    allow_unclassified: bool,
) -> list[dict]:
    """Newest readable history after scope and workplace policy filtering."""
    visible: list[dict] = []
    before = 0
    while len(visible) < limit:
        where = "WHERE id < ?" if before else "WHERE 1 = 1"
        params: list[str | int] = []
        if before:
            params.append(before)
        if status:
            where += " AND status = ?"
            params.append(status)
        params.append(_REVIEW_SCAN_BATCH)
        rows = db.query(
            f"SELECT * FROM pending_changes {where} ORDER BY id DESC LIMIT ?",  # noqa: S608 - where contains only static clauses
            tuple(params),
        )
        if not rows:
            break
        readable = _readable(rows, viewer)
        if resource_filter is not None:
            readable = filter_policy_resources(
                readable,
                resource_filter,
                allow_unclassified=allow_unclassified,
                viewer=viewer,
            )
        visible.extend(readable)
        before = int(rows[-1]["id"])
        if len(rows) < _REVIEW_SCAN_BATCH:
            break
    return visible[:limit]


def list_changes(
    status: str = "pending",
    viewer: scope.Viewer = scope.NOBODY,
    *,
    after: int = 0,
    limit: int = 200,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None = None,
    allow_unclassified: bool = True,
) -> list[dict]:
    if status == "pending":
        rows = pending_changes_page(
            viewer,
            after=after,
            limit=limit,
            resource_filter=resource_filter,
            allow_unclassified=allow_unclassified,
        )
    else:
        # a settled verdict and its note can be judgment of a person
        # (settled_visible). Pending rows stay: the review flow decides those.
        rows = settled_visible(
            _settled_changes_page(status, viewer, limit, resource_filter, allow_unclassified),
            viewer.name,
        )
    invocation_ids = [
        int(row["id"]) for row in rows if (row["entity"], row["action"]) in lexicon.REVIEW_ONLY
    ]
    execution = {}
    if invocation_ids:
        marks = ",".join("?" for _ in invocation_ids)
        sql = (
            "SELECT change_id, status, error_code FROM extension_review_invocations"  # noqa: S608 - controlled placeholders
            f" WHERE change_id IN ({marks})"
        )
        execution = {int(row["change_id"]): row for row in db.query(sql, tuple(invocation_ids))}
    # only the pairs on THIS page: trust_scores computes for every pair in
    # the settled history, and a queue of 200 rows from one proposer would
    # otherwise pay for every agent the deployment has ever had.
    from .users import person_agent_visible

    record = _trust_by_pair({(r["proposed_by"], r["entity"]) for r in rows}) if rows else {}
    evidence_rows: list[dict] = []
    for r in rows:
        r["payload"] = json.loads(r["payload"])
        # The saved decision carries the requester's resolved roles,
        # capabilities and directory attributes, plus the resource attributes
        # the rule inspected. filter_policy_resources already strips it from
        # the rows it returns; this is the other reader of the same column.
        r.pop("policy_context", None)
        r["policy_obligations"] = json.loads(r.get("policy_obligations") or "[]")
        r["approver_groups"] = json.loads(r.get("approver_groups") or "[]")
        r["approver_capabilities"] = json.loads(r.get("approver_capabilities") or "[]")
        # what this proposal is CALLED, resolved here so the header, the
        # checkbox label and the notification cannot drift apart
        r["label"] = lexicon.phrase(r["entity"], r["action"])
        if stored := execution.get(int(r["id"])):
            r["execution_status"] = stored["status"]
            r["execution_error_code"] = stored["error_code"]
        # the UI shows whose verdict this is - acceptance belongs to the sponsor
        if r["entity"] == "task_completion":
            r["sponsor"] = _sponsor_of(r)
            # the KEY is absent when there is no evidence, never an empty
            # object: `{}` is truthy in JavaScript, so the renderer's
            # `c.evidence ? <AcceptanceEvidence …>` guard passes and the
            # component reads `.length` of an absent worklog - one deleted or
            # unreadable task takes down the whole Approvals list, which is the
            # surface where that proposal gets cleaned up
            evidence = _acceptance_evidence(r, viewer)
            if evidence:
                r["evidence"] = evidence
                evidence_rows.append(evidence)
        # a person agent's approval record is that person's judgment
        r["record"] = (
            record.get((r["proposed_by"], r["entity"]))
            if person_agent_visible(r["proposed_by"], viewer.name)
            else None
        )
    resolved = _criteria_refs(
        [str(evidence["acceptance_criteria"] or "") for evidence in evidence_rows],
        viewer,
        resource_filter,
    )
    for evidence, refs in zip(evidence_rows, resolved, strict=True):
        evidence["criteria_refs"] = refs
    return rows


# How many worklog notes ride along with an acceptance proposal. The sponsor
# needs the shape of the work and its latest state, not the whole log - the
# panel behind the task link holds all of it (frontend/components/task-peek).
_EVIDENCE_NOTES = 5

# Entities a criterion can name whose current state the evidence card shows.
# Only tables with a status column; lesson/finding/intake/proposal render as
# text in the criterion and get no chip.
_CRITERIA_STATUS = {
    "task": "tasks",
    "milestone": "milestones",
    "blocker": "blockers",
    "question": "questions",
    "decision": "decisions",
    "promise": "promises",
    "engagement": "engagements",
}


_EVIDENCE_REFS = 20


def _criteria_refs(
    criteria: list[str],
    viewer: scope.Viewer,
    resource_filter: Callable[[str, int, dict[str, str]], bool] | None,
) -> list[list[dict]]:
    """Resolve one page of criterion references in bounded entity batches."""
    from . import policy_context
    from . import refs as entity_refs

    parsed = [
        [
            ref
            for ref in entity_refs.refs(text[:1000])[:_EVIDENCE_REFS]
            if str(ref["entity"]) in _CRITERIA_STATUS
        ]
        for text in criteria
    ]
    resources = [(str(ref["entity"]), int(ref["id"])) for refs in parsed for ref in refs]
    contexts = policy_context.resource_contexts(resources, viewer)
    permitted = {
        resource
        for resource, attributes in contexts.items()
        if str(attributes.get("relationship_conflict") or "").lower() != "true"
        and (resource_filter is None or resource_filter(resource[0], resource[1], attributes))
    }
    states: dict[tuple[str, int], str] = {}
    for entity, table in _CRITERIA_STATUS.items():
        ids = sorted(rid for kind, rid in permitted if kind == entity)
        if not ids:
            continue
        marks = ",".join("?" for _ in ids)
        visible, params = scope.visible_filter(viewer, table)
        rows = db.query(
            f"SELECT id, status FROM {table} WHERE id IN ({marks}) AND {visible}",  # noqa: S608 - closed table map, controlled marks, scope fragment
            (*ids, *params),
        )
        states.update({(entity, int(row["id"])): str(row["status"]) for row in rows})
    return [
        [
            {
                **ref,
                "state": states.get((str(ref["entity"]), int(ref["id"])), ""),
            }
            for ref in refs
        ]
        for refs in parsed
    ]


def _acceptance_evidence(change: dict, viewer: scope.Viewer) -> dict:
    """The worklog and task state a sponsor judges an acceptance ON.

    Without it the verdict controls sit two navigations from the evidence: the
    only other web surface that shows a worklog is the task peek, so the
    sponsor leaves the decision screen, finds the task, reads the log, comes
    back and votes from memory.

    Read through `delegation.list_worklog`, which carries the delegation door -
    a sponsor may read the log of the task they sponsor whether or not a tier
    filter reaches it. Returns {} rather than raising when the task is gone or
    unreadable: a proposal whose task was deleted must still be rejectable, and
    the queue is the surface where that clean-up happens. The caller drops the
    key entirely on {} - see list_changes for why an empty object is not safe
    to send.
    """
    from .delegation import list_worklog

    task_id = change["entity_id"]
    if not task_id:
        return {}
    # viewer-filtered, like every other read of a scoped table. The proposal
    # row already passed `_readable`, but that tests the SUMMARY's target and
    # this query returns the task's own title and forge link - a second read
    # needs its own filter or it is a second door onto the same row.
    tfrag, tp = scope.visible_filter(viewer, "tasks")
    task = db.query_one(
        # acceptance_criteria is the sponsor's own definition of done, written
        # at delegation - the verdict below is the read it was written for
        "SELECT id, title, status, delegated_agent, forge_url,"  # noqa: S608 - scope.visible_filter emits only bound marks
        " acceptance_criteria FROM tasks"
        f" WHERE id = ? AND {tfrag}",
        (task_id, *tp),
    )
    if not task:
        return {}
    # Whether the person judging this is the person who was on the hook when
    # the work was submitted. Authority follows the CURRENT sponsor by design
    # (pending_changes.sponsor_at_submission, 001_baseline.sql), so this is a receipt and not a refusal:
    # a reviewer must see the handover before they press Approve.
    was = str(change.get("sponsor_at_submission") or "")
    now = _sponsor_of(change)
    handover = was if was and was != now else ""
    try:
        # actor = the VIEWER's own name, never the proposer's. The proposer is
        # the delegated agent, and passing its name would open the delegation
        # door on behalf of whoever happened to load the queue - a crew
        # worklog served to a reviewer outside the crew. Passed this way the
        # door opens for exactly one reader, the sponsor, which is the same
        # pair report_progress lets write.
        notes = list_worklog(
            task_id,
            limit=_EVIDENCE_NOTES,
            viewer=viewer,
            actor=viewer.name,
        )
    except db.NotFound:
        # A SCOPE refusal only, never a bare Exception: the reviewer still has
        # to be able to REJECT a proposal whose task went private or vanished,
        # and this surface is where that clean-up happens - but a real database
        # fault swallowed here renders as "no notes were filed" beside live
        # Approve controls, which is a different sentence with a different
        # meaning.
        notes = []
    return {
        **task,
        "worklog": notes,
        "sponsor_was": handover,
    }


def _trust_by_pair(wanted: set[tuple[str, str]]) -> dict[tuple[str, str], dict]:
    """This proposer's record on THIS entity, keyed for the queue.

    The queue is the one screen where the record decides something, so it
    rides each card here. Read from `delegation.trust_scores` rather than
    recomputed - a second definition of "streak" that disagreed with the
    promotion job would be worse than none.

    Scoped to the pairs the page actually shows. `trust_scores` runs a
    per-pair lookup for every pair in the settled history, so an unscoped
    call grows with the deployment's age rather than with the page.
    """
    from .delegation import (
        TRUST_STREAK,
        _authority_cutoff,
        _judged_pairs,
        promotion_blocked,
        trust_blocked,
        trust_scores,
    )
    from .users import is_agent

    # Why no streak CAN form, when none can - the same sentence Team → Agents
    # renders above its trust card. In trusted-header mode a verdict is
    # weak, so `recent_streak` is 0 for everyone: without this the row reads
    # "8 of 8 approved (100%) · no run of approvals", which states a perfect
    # record and no run of approvals in one breath, and the promotion line
    # never appears. An operator's fix, not a wait.
    # remedy=False: this sentence rides every proposal card, and the env-var
    # instruction inside the full version is the operator's, not the
    # reviewer's - Team → Agents keeps the version that says the fix.
    blocked = trust_blocked(remedy=False)
    # one scan for the whole page: promotion_blocked below would otherwise
    # re-read every authority proposal per row (services/delegation.py)
    judged = _judged_pairs(_authority_cutoff())
    out: dict[tuple[str, str], dict] = {}
    for t in trust_scores(wanted):
        # AGENT proposers only. Ingest files proposals under the person who
        # pasted the notes (services/ingest.py, origin='human'), and /review is
        # team-visible - so keying this on the proposer alone would put one
        # teammate's approval history in front of the whole roster, which is
        # person-level data judging the PAST. The anti-surveillance rule is
        # enforced in the service layer, not by hoping a caller filters.
        # It is also the wrong question: the record exists to decide whether an
        # AGENT has earned more autonomy. Nobody scores a colleague's rate.
        if not is_agent(t["agent"]):
            continue
        # a pair whose only verdicts came from routines has no hand record
        # (delegation.ROUTINE_JOIN): the card would state "0 of 0 approved"
        # beside the weekly acceptance it asks the sponsor to judge
        if not t["proposed"]:
            continue
        out[(t["agent"], t["entity"])] = {
            "approved": t["approved"],
            "proposed": t["proposed"],
            "approval_rate": t["approval_rate"],
            "streak": t["recent_streak"],
            "streak_blocked": blocked,
            "level": t.get("effective_level", t["current_level"]),
            # said at the verdict, where the approval that earns it happens.
            # Only when this verdict is the one that closes the streak AND a
            # promotion is actually available from here - trust_scores makes
            # the same `review` check for its own suggestion.
            # asks delegation, never restates its rule: promotion_blocked
            # refuses the ALWAYS_REVIEW and NO_AUTHORITY entities and stays
            # silent for 28 days after a human declines. task_completion is
            # in NO_AUTHORITY and is also the entity a delegated agent
            # proposes on MOST, so a restatement here promises a promotion
            # that can never be filed, on the common case.
            "promotes_at": (
                TRUST_STREAK
                if t["recent_streak"] == TRUST_STREAK - 1
                and not promotion_blocked(t["agent"], t["entity"], t["current_level"], judged)
                else 0
            ),
        }
    return out
