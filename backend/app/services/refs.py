"""Entity references inside a generated sentence.

Skein's deterministic producers write receipts as prose - "milestone #4 'Cutover'
overdue since 2026-08-01", "task #12 'Wire the gate' waiting on blocker #3". The
prose is the right output for an artifact, which is markdown on disk and has
nowhere to put a link. It is the wrong output for a screen: a reader given a row
id and no way to open it goes hunting by eye, which is the cost this whole layer
exists to remove.

Rather than rewrite every producer to emit structured rows - thirty call sites,
each with an artifact reader that still needs the sentence - this parses the
grammar the producers already share. One grammar, one place, and a receipt gains
its links on the day its producer is written rather than the day somebody
remembers to convert it.

The grammar is `<entity> #<id>`, case-insensitive, where `<entity>` is a word
this file knows. An unknown word is NOT a reference: `PR #42` and `sprint #3`
name somebody else's numbering, and a link that opens the wrong row is worse
than no link. `#42` bare is deliberately not matched either - git trailers give
it the task meaning, but a receipt that means a task says "task".
"""

import json
import re
from collections.abc import Callable

from .. import db
from . import policy_context, scope

ResourceFilter = Callable[[str, int, dict[str, str]], bool]

# Entity word -> the page that shows one row of it. Kept in step with
# frontend/lib/entity-ref.ts (tests/test_agenda_refs.py): a word missing there
# renders as plain text.
TARGETS = {
    "task": "task",
    "milestone": "milestone",
    "blocker": "blocker",
    "question": "question",
    "decision": "decision",
    "promise": "promise",
    "proposal": "proposal",
    "engagement": "engagement",
    "lesson": "lesson",
    "finding": "finding",
    "intake": "intake",
    "event": "event",
}

# Read only AFTER scope and policy permit the row, or a chip republishes a
# private title.
_TITLE_SOURCE = {
    "task": ("tasks", "title"),
    "milestone": ("milestones", "title"),
    "blocker": ("blockers", "title"),
    "question": ("questions", "question"),
    "decision": ("decisions", "title"),
    "promise": ("promises", "promise"),
    "engagement": ("engagements", "name"),
    "lesson": ("lessons", "title"),
    "finding": ("findings", "message"),
    "intake": ("intake_requests", "title"),
    "event": ("events", "title"),
}

_REF = re.compile(r"\b(" + "|".join(TARGETS) + r")\s+#(\d+)\b", re.IGNORECASE)

# A row's own title, as producers quote it (wording.quoted): a person's text,
# so a task called "Follow up on decision #4" must not link. [^'\n], so an
# unbalanced apostrophe does not pair across lines.
_QUOTED = re.compile(r"'[^'\n]*'")


def refs(text: str, *, quoted: bool = True) -> list[dict]:
    """Every entity reference in one generated sentence, in reading order.

    Only in the GENERATED frame. Single-quoted spans are the row titles the
    producers interpolate, and a reference found inside one was written by a
    teammate about something else.

    `quoted=False` is for text a person wrote, which has no frame: there an
    apostrophe is a word, and with blanking on, "Mira's blocker #4 ... don't"
    loses the reference between the two.

    Deduped on (entity, id): "task #12 waiting on task #12" is a cycle a
    producer can emit, and two chips for one row reads as two rows.
    """
    # Blanked with spaces, so the words on each side stay apart.
    frame = _QUOTED.sub(lambda m: " " * len(m.group(0)), text or "") if quoted else text or ""
    out: list[dict] = []
    seen: set[tuple[str, int]] = set()
    for m in _REF.finditer(frame):
        entity, rid = m.group(1).lower(), int(m.group(2))
        if (entity, rid) in seen:
            continue
        seen.add((entity, rid))
        out.append({"entity": entity, "id": rid})
    return out


def _quoted_records(receipt: dict) -> list[tuple[str, int]] | None:
    """The records whose text a finding holds, read from its receipt. None if
    the receipt has a title and names no record, because nothing can judge it."""
    for key, value in receipt.items():
        entity = key.removesuffix("_ids").removesuffix("_id")
        # task_abandoned stores the task itself, meeting_no_outcome a list
        found = value.get("id") if isinstance(value, dict) else value
        rows = found if isinstance(found, list) else [found]
        ids = [row for row in rows if isinstance(row, int)]
        if entity in TARGETS and ids and len(ids) == len(rows):
            return [(entity, i) for i in ids]
    return None if "title" in receipt else []


def findings_to_show(
    receipts: dict[int, dict], viewer: scope.Viewer, resource_filter: ResourceFilter
) -> set[int]:
    """The findings, given as id -> receipt, whose quoted records this reader
    can read and the rules permit. A finding's message holds the text of those
    records, so a decision about the finding alone publishes it."""
    quoted = {fid: _quoted_records(receipt) for fid, receipt in receipts.items()}
    contexts = policy_context.resource_contexts(
        [record for records in quoted.values() for record in records or []], viewer
    )
    return {
        fid
        for fid, records in quoted.items()
        if records is not None
        and all(r in contexts and resource_filter(*r, contexts[r]) for r in records)
    }


def readable_refs(
    text: str,
    viewer: scope.Viewer,
    *,
    resource_filter: ResourceFilter | None = None,
    proposal_filter: ResourceFilter | None = None,
    allow_unclassified_proposals: bool = True,
    quoted: bool = True,
) -> list[dict]:
    """Return references whose current destination can show the target."""
    parsed = refs(text, quoted=quoted)
    resources = [
        (str(ref["entity"]), int(ref["id"]))
        for ref in parsed
        if ref["entity"] != "proposal" and policy_context.supports_resource(str(ref["entity"]))
    ]
    contexts = policy_context.resource_contexts(resources, viewer)

    def permits(
        resource: tuple[str, int],
        attributes: dict[str, str],
        resource_policy: ResourceFilter | None,
    ) -> bool:
        if str(attributes.get("relationship_conflict") or "").lower() == "true":
            return False
        return resource_policy is None or resource_policy(resource[0], resource[1], attributes)

    available = {
        resource
        for resource, attributes in contexts.items()
        if permits(resource, attributes, resource_filter)
    }
    if findings := [entity_id for kind, entity_id in available if kind == "finding"]:
        marks = ", ".join("?" for _ in findings)
        shown = findings_to_show(
            {
                int(row["id"]): json.loads(row["receipt"])
                for row in db.query(
                    f"SELECT id, receipt FROM findings WHERE id IN ({marks})",  # noqa: S608 - bound marks
                    tuple(findings),
                )
            },
            viewer,
            lambda entity, entity_id, context: permits(
                (entity, entity_id), context, resource_filter
            ),
        )
        available -= {("finding", entity_id) for entity_id in findings if entity_id not in shown}

    titles: dict[tuple[str, int], str] = {}
    proposal_ids = {int(ref["id"]) for ref in parsed if ref["entity"] == "proposal"}
    if proposal_ids:
        from . import review

        def proposal_permits(entity: str, entity_id: int, attributes: dict[str, str]) -> bool:
            return permits((entity, entity_id), attributes, proposal_filter)

        proposals = review.pending_changes_by_ids(
            proposal_ids,
            viewer,
            resource_filter=proposal_permits,
            allow_unclassified=allow_unclassified_proposals,
        )
        for row in proposals:
            key = ("proposal", int(row["id"]))
            available.add(key)
            titles[key] = str(row.get("summary") or "")

    for entity, (table, column) in _TITLE_SOURCE.items():
        ids = sorted(entity_id for kind, entity_id in available if kind == entity)
        if not ids:
            continue
        if table in scope.CLASSIFIED:
            visible, params = scope.visible_filter(viewer, table)
        else:
            # findings carry no tier (scope.UNSCOPED), and visible_filter
            # raises KeyError for them. policy_context admitted the id above.
            visible, params = "TRUE", []
        marks = ", ".join("?" for _ in ids)
        for title_row in db.query(
            f"SELECT id, {column} AS title FROM {table}"  # noqa: S608 - constant map
            f" WHERE id IN ({marks}) AND {visible}",
            (*ids, *params),
        ):
            titles[(entity, int(title_row["id"]))] = str(title_row.get("title") or "")

    return [
        {**ref, **({"title": titles[key]} if titles.get(key) else {})}
        for ref in parsed
        if (key := (str(ref["entity"]), int(ref["id"]))) in available
    ]


def receipt(text: str) -> dict:
    """One receipt as the UI reads it: the sentence, and what it points at.

    The sentence is preserved verbatim and stays first. A reader must be able
    to understand a receipt without following anything, because the artifact
    on disk carries the same words with no links at all.
    """
    return {"message": text, "refs": refs(text)}
