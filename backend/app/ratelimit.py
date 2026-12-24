"""Tiny in-process, per-user sliding-window rate caps for flood-prone write
endpoints (capture, ingest). Not a security control - a DoS-annoyance guard
for a single-process trusted-network deployment.

The per-person WINDOWS are process-local: restarting resets them, and a
second process gets its own, so a person's effective cap is the limit times
the process count. The LIMITS are not - three of them are stored in
app_settings and shared across every process (see TUNED below, and
services/tuning.py). Do not read the process-local note as covering both.

Not a security control, with one exception that decides what may be tuned
and where the count lives: `signin`, `forge_addr`, `verify`,
`export`, and `backup` bound an UNAUTHENTICATED caller or a whole-deployment
cost, so they are withheld from the admin surface, stay code-only (a deploy
changes them), and count in the database (SHARED, the rate_hits table) so
every process adds to one window. Adding one of them to TUNED hands an
administrator the dial that holds an unsigned caller off the identity
provider."""

import contextlib
import math
import time
from collections import defaultdict, deque
from threading import Lock

from . import config, db

_hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)
_lock = Lock()


class RateLimited(ValueError):
    """A refused call, carrying when a retry can succeed.

    Subclasses ValueError so the agent gate (tools/_gate.py) and the mock
    agent keep catching it as the plain-string refusal they hand to the
    model. main.py maps it to 429 with a Retry-After header, not the 400 of a
    bare ValueError: a refused-for-now request that is wire-identical to a
    malformed one gives no client a reason to back off.
    """

    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.retry_after = retry_after


def client_addr(request) -> str:
    """The caller's address, for the per-address caps (signin, forge_addr).

    X-Forwarded-For is read only to the depth the operator declared in
    SKEIN_TRUST_PROXY_HOPS. Each trusted proxy APPENDS the peer address it
    saw, so the rightmost N entries are ours and entry -N is the client as
    the outermost trusted proxy saw it; everything left of that is
    caller-typed text. At 0 hops the header is ignored - trusting it on a
    direct connection lets any caller pick their own bucket key, which
    unmakes the cap."""
    hops = config.TRUST_PROXY_HOPS
    if hops > 0:
        raw = request.headers.get("x-forwarded-for", "")
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if len(parts) >= hops:
            return parts[-hops]
    return request.client.host if request.client else "unknown"


WINDOW_SECONDS = 60.0
LIMITS = {
    "capture": 30,
    "ingest": 6,
    # the palette asks at each pause in the typing, and those reads must not
    # spend the budget that files the line
    "capture_preview": 120,
    "keys_request": 3,
    "feedback": 12,
    "delete": 20,
    "absence": 10,
    "ritual": 4,
    "memory": 10,
    # its own bucket, not the shared `write` one: the private journal is the
    # single store that export, FTS, MCP and every agent surface structurally
    # never open, so nothing else would notice a flood - and a
    # manager who spends the write budget planning a week must still be able
    # to record a 1:1 note. Same reasoning that gave `forge` its own bucket.
    "private": 20,
    # a brief pull files a private audit row. Its own bucket, larger than
    # `private`: People pulls one per click, and clicking through the team
    # must not spend the budget for writing 1:1 notes
    "brief": 60,
    "chat": 20,
    # a read, but unindexed: each search scans the caller's chats
    # (chat_threads.search_chats) under a statement timeout
    "chat_search": 30,
    # every MCP tool call, reads included: bodies share the thread pool with
    # the sync REST handlers, and a client looping on list_tasks starves them
    "mcp": 120,
    "write": 30,  # generic create-endpoint cap - content rows per person
    "artifact": 4,  # digest/readout/handoff each write a file per call
    # its own bucket rather than `write`: one upload can be 8 MB of body and a
    # file on the volume, so it is metered against disk and bandwidth rather
    # than against the content rows a person files in a planning hour
    "upload": 12,
    "verify": 2,  # full-chain walk over an unpruned table - the priciest read
    "export": 2,  # one snapshot materializes every portable work table
    # a person's own export reads every record they wrote and every chat
    "my_export": 2,
    "backup": 2,  # pg_dump plus an optional second dump and mirror copy
    # per-row provenance. Ids are a dense integer space and this answers about
    # ONE row, so an uncapped GET is the mechanism that turns a per-row
    # disclosure into a dataset. Generous for a person opening panels, useless
    # for a script walking ids.
    "provenance": 60,
    # an UNAUTHENTICATED caller can use sign-in to make us call out to the
    # identity provider. Generous for a person signing in, useless as an
    # amplifier. Keyed by client address, since a signed-out caller has no name.
    # GET /api/auth/config can cause a discovery fetch outside this cap, which
    # oidc.metadata bounds with one fetch at a time and a cooldown.
    "signin": 10,
    # the forge webhook, metered as ONE integration rather than per pusher: a
    # signed caller must never be able to spend a named teammate's write
    # budget, and a busy monorepo pushes more than a person types.
    "forge": 120,
    # every delivery, counted by ADDRESS before the signature is checked. The
    # `forge` bucket above cannot cover an unsigned caller - it is keyed on a
    # name we only trust after verifying - so without this a caller holding no
    # credential buys an HMAC over the whole body at line rate.
    "forge_addr": 600,
}
# X-User is client-supplied - bound the key space. 4096 leaves room for a
# team plus every agent identity that writes without a requester behind it
# (MCP, the scheduler).
MAX_KEYS = 4096
# What the cap counts, per surface. A signed-out caller has no name, so the
# signin cap counts addresses - and the refusal must not claim otherwise.
# Behind a reverse proxy, SKEIN_TRUST_PROXY_HOPS is what makes an address
# mean a caller: at the default 0 every browser shares the proxy's address,
# and so one signin bucket for the whole deployment.
# `write` has no entry ON PURPOSE, and the "per person" fallback is what it
# needs: REST creates key on the caller, and tools/_gate.py keys on the human
# who asked. The one path where that is not a person is MCP and the scheduler,
# where no human stands behind the write and the key falls back to the agent
# name - the refusal is read there by a model, not by the person it names.
PER = {
    "signin": "per address",
    "forge": "for the whole integration",
    "forge_addr": "per address",
    "verify": "for the whole deployment",
    "export": "for the whole deployment",
    "backup": "for the whole deployment",
}
# What to CALL each surface in a refusal. The dict keys above are bucket
# names, and a reader who trips the cap was shown one verbatim: "The limit
# for keys_request is 3 per minute." A surface with no entry here reads
# acceptably as itself (chat, write, capture, ingest, memory, delete, private).
NAMED = {
    "capture_preview": "capture previews",
    "keys_request": "key requests",
    "forge_addr": "webhook deliveries",
    "signin": "sign-ins",
    "verify": "chain checks",
    "export": "exports",
    "my_export": "exports of your data",
    "backup": "database backups",
    "artifact": "digests and readouts",
    "ritual": "rituals",
    "absence": "absences",
    "chat_search": "chat searches",
}


# Surfaces an administrator can retune at runtime, mapped to their knob
# (services/tuning.py). Every OTHER surface stays code-only on purpose: the
# ones left out bound an unauthenticated caller (signin, forge_addr) or a
# whole-deployment cost (verify, export), and those change only with a
# deploy, never from an admin's form.
TUNED = {"chat": "chat_limit", "write": "write_limit", "capture": "capture_limit"}
# Counted in the database, as fixed windows: a process-local count would
# multiply each of these by the process count, and each bounds something a
# second process cannot be allowed to double (services/leases.py prunes).
SHARED = frozenset({"signin", "forge_addr", "verify", "export", "backup"})


def _tuned(surface: str, fallback: int) -> int:
    knob = TUNED.get(surface)
    if knob is None:
        return fallback
    try:
        # imported here, not at module scope: services/tuning.py reads the
        # LIMITS above for its defaults, and a top-level import is a cycle
        from .services.tuning import override_of

        got = override_of(knob)
        return got if got is not None else fallback
    except Exception:
        # the cap must survive a database that cannot answer - degrading to
        # the code default keeps the guard ON, where raising would 500 a
        # write because a SETTINGS lookup failed
        return fallback


def check(surface: str, user: str, cost: int = 1) -> None:
    """Raise RateLimited (→ 429 + Retry-After, main.py) when user exceeded
    the per-minute cap.

    cost > 1 charges one request for several slots, for a surface where ONE
    call does the work of many. A flock turn is one agent loop per member plus
    the merge (routes/chat.py), so charging it as a single chat turn let one
    message buy several turns of model spend inside the same cap. THIS CALL is
    all-or-nothing: an over-budget one takes no slots. That is not a claim
    about a whole request - the flock path already spent one slot at the top of
    the route before it knew the flock's size, and that slot stays spent.
    """
    limit = LIMITS.get(surface)
    if limit is None:
        return
    limit = _tuned(surface, limit)
    # a caller computing cost from data (a member count) must never reach zero
    # by arithmetic accident and turn the cap into a no-op
    cost = max(1, cost)
    if cost > limit:
        # reachable when an admin sets chat_limit below a flock or shared-chat
        # charge (at most 4, routes/chat.py). A full window of waiting never
        # makes room for this request, and window[need - 1] below would index
        # past the deque.
        raise RateLimited(
            f"Skein refused this request. One request cannot use {cost}"
            f" {NAMED.get(surface, surface)} slots, and the limit is {limit} per minute"
            f" {PER.get(surface, 'per person')}. Send a smaller request.",
            retry_after=int(WINDOW_SECONDS),
        )
    if surface in SHARED:
        _check_shared(surface, user, cost, limit)
        return
    now = time.monotonic()
    key = (surface, user)
    with _lock:
        # shed drained windows so rotated X-User names can't grow the dict
        for k in [k for k, w in _hits.items() if k != key and w and now - w[-1] > WINDOW_SECONDS]:
            del _hits[k]
        if key not in _hits and len(_hits) >= MAX_KEYS:
            # evict the longest-idle window instead of refusing - a name
            # flood must not lock out the next REAL teammate's first write
            oldest = min((k for k in _hits if k != key), key=lambda k: _hits[k][-1], default=None)
            if oldest is not None:
                del _hits[oldest]
        window = _hits[key]
        while window and now - window[0] > WINDOW_SECONDS:
            window.popleft()
        if len(window) + cost > limit:
            # _hits is a defaultdict, so the line above MATERIALIZED this key.
            # No path reaches here with an empty window today: 0 + cost exceeds
            # the limit only when cost does, and the `cost > limit` refusal at
            # the top already raised for that. If that refusal moves below
            # this point, this branch still drops the key before
            # window[need - 1] raises on the empty deque. A key left empty is
            # permanent: the shed loop skips empty windows, it counts toward
            # MAX_KEYS, and the eviction above reads _hits[k][-1] on every
            # surface's key - which is an IndexError on an empty one, surfacing
            # as a 500 somewhere unrelated.
            if not window:
                del _hits[key]
            # window[need - 1] is the timestamp whose expiry first makes room
            # for `cost` slots, so the wait is exact, not a window-sized guess
            need = len(window) + cost - limit
            wait = max(1, math.ceil(WINDOW_SECONDS - (now - window[need - 1])))
            raise _refusal(surface, limit, cost, wait)
        window.extend([now] * cost)


def _refusal(surface: str, limit: int, cost: int, wait: int) -> RateLimited:
    unit = "second" if wait == 1 else "seconds"
    # names the noun: a bare "of them" points at the LIMIT, the nearest
    # number, and the word `slots` appears nowhere else in the sentence
    uses = f" This request uses {cost} slots." if cost > 1 else ""
    return RateLimited(
        f"Skein refused this request. The limit for {NAMED.get(surface, surface)} is {limit}"
        f" per minute {PER.get(surface, 'per person')}.{uses}"
        f" Wait {wait} {unit}, then send the request again.",
        retry_after=wait,
    )


def _window() -> int:
    return int(time.time() // WINDOW_SECONDS)


def _check_shared(surface: str, user: str, cost: int, limit: int) -> None:
    window = _window()
    # One statement decides and counts: a read-then-write from two processes
    # would both read room and both take it.
    # Unsigned requests must not occupy a worker indefinitely behind a held
    # counter row. transaction() bounds the lock wait as well as pool access.
    with db.transaction(pool_timeout=1):
        taken = db.query_one(
            "INSERT INTO rate_hits (surface, key, window_start, count) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (surface, key, window_start) DO UPDATE"
            " SET count = rate_hits.count + EXCLUDED.count"
            " WHERE rate_hits.count + EXCLUDED.count <= ? RETURNING count",
            (surface, user, window, cost, limit),
        )
    if taken is None:
        wait = max(1, math.ceil((window + 1) * WINDOW_SECONDS - time.time()))
        raise _refusal(surface, limit, cost, wait)


def prune() -> int:
    """Drop windows no request can still count against."""
    return db.execute_rowcount("DELETE FROM rate_hits WHERE window_start < ?", (_window() - 1,))


def reset_memory() -> None:
    with _lock:
        _hits.clear()


def reset() -> None:
    reset_memory()
    # Test-only: a suite without a database still resets the memory half.
    with contextlib.suppress(Exception):
        db.execute("DELETE FROM rate_hits")
