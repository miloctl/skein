"""Versioned public events and durable subscriber delivery."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from inspect import isawaitable
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from .. import db
from ..extensions.policy import PolicyEffect, PolicyInput, PolicyResource

if TYPE_CHECKING:
    from ..extensions.contracts import EventContribution, EventExecutionContext

log = logging.getLogger("skein.extensions.events")

# The complete version 1 catalog. Composition validates every subscription
# against it, so a new emitter that is not added here is unreachable for
# every subscriber.
EVENT_TYPES = (
    "skein.task.created",
    "skein.task.updated",
    "skein.blocker.created",
    "skein.blocker.updated",
    "skein.promise.created",
    "skein.promise.updated",
)
EVENT_SCHEMA_VERSIONS = (1,)


# The ceiling lets max_attempts=100 finish in five days, before retention
# deletes the event (services/retention.py::EXTENSION_EVENT_DAYS).
_LONGEST_WAIT_MINUTES = 64


class _DeliveryRefused(RuntimeError):
    def __init__(self, code: str, *, terminal: bool) -> None:
        super().__init__(code)
        self.code = code
        self.terminal = terminal


class EventActor(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    kind: str


class ResourceReference(BaseModel):
    model_config = ConfigDict(frozen=True)

    type: str
    id: str


class DomainEvent(BaseModel):
    """The public event envelope. Schema version 1 excludes row bodies."""

    model_config = ConfigDict(frozen=True)

    event_id: str
    event_type: str
    schema_version: int = 1
    timestamp: str
    actor: EventActor
    origin: str
    resource: ResourceReference
    changes: tuple[str, ...] = ()
    correlation_id: str = ""
    visibility: str = "workspace"


def _emit_event(
    event_type: str,
    *,
    actor: EventActor,
    origin: str,
    resource: ResourceReference,
    changes: Sequence[str] = (),
    correlation_id: str = "",
    visibility: str = "workspace",
) -> DomainEvent:
    """Write one event into the ambient core transaction."""
    if event_type not in EVENT_TYPES:
        raise ValueError(f"event type {event_type!r} is not in the published catalog")
    event = DomainEvent(
        event_id=str(uuid4()),
        event_type=event_type,
        timestamp=db.now(),
        actor=actor,
        origin=origin,
        resource=resource,
        changes=tuple(dict.fromkeys(changes)),
        correlation_id=correlation_id,
        visibility=visibility,
    )
    db.execute(
        "INSERT INTO extension_outbox"
        " (event_id, event_type, schema_version, payload, visibility, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            event.event_id,
            event.event_type,
            event.schema_version,
            event.model_dump_json(),
            event.visibility,
            event.timestamp,
        ),
    )
    return event


def _matches(contribution: EventContribution, event: DomainEvent) -> bool:
    return (
        event.event_type in contribution.event_types
        and event.schema_version in contribution.schema_versions
        and event.visibility in contribution.visibilities
    )


def _ago(period: timedelta) -> str:
    return (datetime.fromisoformat(db.now()) - period).isoformat(timespec="seconds")


def _waits(attempt: Mapping | None) -> bool:
    """Whether a failed delivery is not due yet: 4, 16, then 64 minutes.

    The first retry is due at once, because the job runs one minute later. A
    package's own test calls dispatch_events two times to see that retry."""
    if not attempt or attempt["attempts"] < 2:
        return False
    minutes = min(4 ** (int(attempt["attempts"]) - 1), _LONGEST_WAIT_MINUTES)
    return attempt["updated_at"] > _ago(timedelta(minutes=minutes))


def _pending_rows(page: int) -> Iterator[tuple[dict, set[str], dict[str, dict]]]:
    """Each pending row, oldest first, with who received it and who failed.

    All of them, not the oldest `page`: rows that wait would fill one page and
    keep new events from a healthy subscriber."""
    after = ("", 0)
    while rows := db.query(
        # (created_at, seq), never (created_at, event_id): timestamps carry
        # one-second precision, and a random UUID tiebreak delivers a task's
        # update before its creation. The created_at prefix keeps
        # idx_extension_outbox_delivery in play.
        "SELECT * FROM extension_outbox WHERE status = 'pending'"
        " AND (created_at, seq) > (?, ?) ORDER BY created_at, seq LIMIT ?",
        (*after, page),
    ):
        after = (rows[-1]["created_at"], rows[-1]["seq"])
        ids = [row["event_id"] for row in rows]
        delivered: dict[str, set[str]] = {}
        for item in db.query(
            "SELECT event_id, subscriber FROM extension_event_deliveries WHERE event_id = ANY(?)",
            (ids,),
        ):
            delivered.setdefault(item["event_id"], set()).add(item["subscriber"])
        attempts: dict[str, dict[str, dict]] = {}
        for item in db.query(
            "SELECT event_id, subscriber, attempts, status, updated_at"
            " FROM extension_event_attempts WHERE event_id = ANY(?)",
            (ids,),
        ):
            attempts.setdefault(item["event_id"], {})[item["subscriber"]] = item
        for row in rows:
            event_id = row["event_id"]
            yield row, delivered.get(event_id, set()), attempts.get(event_id, {})


def open_deliveries(contributions: Sequence[EventContribution]) -> dict[str, int]:
    """Failed deliveries that wait for another try, and those given up in the
    last day. Nothing sends a dead event again, so it must stay visible."""
    return db.query_row(
        "SELECT COUNT(*) FILTER (WHERE a.status = 'pending' AND o.status = 'pending') AS waiting,"
        " COUNT(*) FILTER (WHERE a.status = 'dead' AND a.updated_at > ?) AS dead_last_day"
        " FROM extension_event_attempts a JOIN extension_outbox o USING (event_id)"
        " WHERE a.subscriber = ANY(?)",
        (_ago(timedelta(days=1)), [item.name for item in contributions]),
    )


def dispatch_events(
    contributions: Sequence[EventContribution],
    context: EventExecutionContext,
    *,
    limit: int = 100,
) -> Mapping[str, int]:
    """Deliver pending events once per matching subscriber.

    A handler must use ``event_id`` as its idempotency key. A process can stop
    after the side effect and before the delivery receipt is stored.

    A failed delivery waits before its next try, and later events of the same
    resource wait behind it. ``limit`` counts the events that were tried or
    settled, not those that wait.
    """
    if not contributions:
        # No subscriber is composed AT ALL - the extension is disabled or the
        # composition is core-only. Finalizing here would consume every
        # pending event, so a disable/re-enable cycle would silently lose the
        # backlog. Leave the rows for the composition that can deliver them;
        # retention prunes pending rows at the same age as delivered ones
        # (services/retention.py).
        return {"delivered": 0, "failed": 0, "dead": 0}
    delivered = failed = dead = handled = 0
    held: set[tuple[str, str, str]] = set()
    for row, receipts, tries in _pending_rows(limit):
        if handled >= limit:
            break
        event = DomainEvent.model_validate_json(row["payload"])
        matches = [item for item in contributions if _matches(item, event)]
        pending_subscribers = False
        dead_subscribers = False
        tried = False
        row_error_code = ""
        for contribution in matches:
            if contribution.name in receipts:
                continue
            attempt = tries.get(contribution.name)
            if attempt and attempt["status"] == "dead":
                dead_subscribers = True
                continue
            # Delivered before the event that waits, a newer one leaves the
            # remote on the older state when the retry lands.
            order = (contribution.name, event.resource.type, event.resource.id)
            if order in held or _waits(attempt):
                held.add(order)
                pending_subscribers = True
                continue
            tried = True
            error_code = "SUBSCRIBER_ERROR"
            terminal = False
            try:
                subject = context.subject_resolver(contribution.service_identity)
                from ..services import policy_context

                try:
                    resource_id = int(event.resource.id)
                except ValueError:
                    resource_id = 0
                domain = policy_context.existing(event.resource.type, resource_id)
                decision = context.policy.decide(
                    PolicyInput(
                        subject,
                        contribution.policy_action,
                        PolicyResource(
                            event.resource.type,
                            event.resource.id,
                            project_type=str(domain.get("project_type") or ""),
                            classification=event.visibility,
                            attributes={"event_type": event.event_type, **domain},
                        ),
                        "event",
                        agent=subject.name,
                        tool=contribution.name,
                        tool_effect=contribution.effect,
                        tool_risk=contribution.risk,
                    )
                )
                if decision.effect != PolicyEffect.PERMIT:
                    raise _DeliveryRefused(
                        (
                            "POLICY_REVIEW_UNSUPPORTED"
                            if decision.effect == PolicyEffect.REVIEW
                            else "POLICY_DENIED"
                        ),
                        terminal=True,
                    )
                from ._owner_work import run_bounded_work_handler
                from .work import _bind_execution_context

                # Owner dispatch, not a bare executor: the facade closes at
                # the deadline, so a subscriber that keeps running cannot
                # write core rows AFTER its delivery is terminally marked
                # COMPLETION_UNKNOWN. Defaults bind the loop variables.
                def invoke_subscriber(
                    services: EventExecutionContext,
                    request: DomainEvent,
                    _handler=contribution.handler,
                ):
                    return _handler(request, services)

                def bind_delivery(
                    bound_work_items,
                    _contribution=contribution,
                    _event=event,
                    _subject=subject,
                ):
                    return _bind_execution_context(
                        bound_work_items,
                        replace(
                            context,
                            work_items=bound_work_items,
                            subject=_subject,
                            delivery_id=f"{_event.event_id}:{_contribution.name}",
                            namespace=_contribution.name,
                        ),
                        subject=_subject,
                        namespace=_contribution.name,
                        receipt_namespace=f"event:{_contribution.name}",
                        correlation_id=f"{_event.event_id}:{_contribution.name}",
                        effect=_contribution.effect,
                        risk=_contribution.risk,
                    )

                bounded = run_bounded_work_handler(
                    context.policy,
                    bind_delivery,
                    invoke_subscriber,
                    event,
                    contribution.timeout_seconds,
                    thread_name="skein-event",
                )
                if bounded.timed_out:
                    raise _DeliveryRefused(
                        (
                            "COMPLETION_UNKNOWN"
                            if contribution.effect in ("write", "unknown")
                            else "SUBSCRIBER_TIMEOUT"
                        ),
                        terminal=contribution.effect in ("write", "unknown"),
                    )
                if isawaitable(bounded.value):
                    close = getattr(bounded.value, "close", None)
                    if close is not None:
                        close()
                    raise _DeliveryRefused("ASYNC_HANDLER_UNSUPPORTED", terminal=True)
                db.execute(
                    "INSERT INTO extension_event_deliveries"
                    " (event_id, subscriber, delivered_at) VALUES (?, ?, ?)"
                    " ON CONFLICT DO NOTHING",
                    (event.event_id, contribution.name, db.now()),
                )
                db.execute(
                    "DELETE FROM extension_event_attempts WHERE event_id = ? AND subscriber = ?",
                    (event.event_id, contribution.name),
                )
            except Exception as exc:
                if isinstance(exc, _DeliveryRefused):
                    error_code = exc.code
                    terminal = exc.terminal
                attempts = int((attempt or {}).get("attempts") or 0) + 1
                status = "dead" if terminal or attempts >= contribution.max_attempts else "pending"
                db.execute(
                    "INSERT INTO extension_event_attempts"
                    " (event_id, subscriber, attempts, status, last_error_code, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(event_id, subscriber) DO UPDATE SET"
                    " attempts = excluded.attempts, status = excluded.status,"
                    " last_error_code = excluded.last_error_code, updated_at = excluded.updated_at",
                    (
                        event.event_id,
                        contribution.name,
                        attempts,
                        status,
                        error_code,
                        db.now(),
                    ),
                )
                dead_subscribers = dead_subscribers or status == "dead"
                if status == "pending":
                    held.add(order)
                    pending_subscribers = True
                row_error_code = error_code
                log.exception(
                    "event subscriber failed",
                    extra={"event_id": event.event_id, "subscriber": contribution.name},
                )
        handled += tried or not pending_subscribers
        if not pending_subscribers:
            final_status = "dead" if dead_subscribers else "delivered"
            db.execute(
                "UPDATE extension_outbox SET status = ?, delivered_at = ?,"
                " last_error_code = ? WHERE event_id = ?",
                (final_status, db.now(), row_error_code, event.event_id),
            )
            if final_status == "dead":
                dead += 1
            else:
                delivered += 1
            continue
        if row_error_code:
            attempts = int(row["attempts"]) + 1
            db.execute(
                "UPDATE extension_outbox SET status = 'pending', attempts = ?,"
                " last_error_code = ? WHERE event_id = ?",
                (attempts, row_error_code, event.event_id),
            )
            failed += 1
    return {"delivered": delivered, "failed": failed, "dead": dead}
