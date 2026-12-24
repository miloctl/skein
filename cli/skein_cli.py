#!/usr/bin/env python3
"""skein - the team platform from your terminal. Stdlib only.

Setup:
    skein config --url http://localhost:8000 --key sk-skein-... [--user you]
    (first key: whoever runs the box mints it with
       `python -m app.bootstrap_key <you>`; later keys: the same command, or
       POST /api/keys with a key you already hold)
    Env fallbacks: SKEIN_URL / SKEIN_API_URL, SKEIN_API_KEY
    (config file wins).

Examples:
    skein capture "todo: ship the API"
    skein standup --today "auth flow" --blockers "waiting on vendor"
    skein standup --draft --today "auth flow"   # yesterday from your activity
    skein my-day
    skein tasks
    skein tasks done 12
    skein blockers add "staging db down" --impact high
    skein search cutover
    skein week draft          # weekly commitment line
    skein promises         # open promises; settle: skein promises settle 3 kept
    skein absences add mira 2026-08-10 2026-08-14   # PTO by default
    skein absences add <you> 2026-08-10 2026-08-14 --team-sees dates
    skein review              # pending proposals; approve/reject by id
    skein review approve 12 -m "looks right"
    skein worklog 22          # a delegated task's progress log
    skein inbox scout         # an agent's ambient inbox
    skein tasks delegate 12 scout   # hand a task to an agent (you sponsor it)
    skein answer 7 "p95 at 250ms is the contract number"
    skein eval                # replay capture classifier vs feedback corpus
    skein context --write AGENTS.md
    skein model              # team-default LLM settings and their sources
    skein install-hooks       # run inside each work repo you want trailer sync in
"""

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path

CONFIG_PATH = Path(os.path.expanduser("~/.config/skein/config.json"))
# how long `skein attention` trusts its cache. A shell prompt runs this on
# EVERY command, so the network call has to be rare; a minute-old count is
# right often enough and wrong harmlessly.
ATTENTION_TTL_S = 60
# A shell prompt runs this between every command. 15 seconds is the API
# default and is a frozen terminal here: a host that DROPS packets (a VPN gone
# down, a firewall) never refuses the connection, so the caller waits the full
# timeout on every keystroke. One second is longer than a healthy local call
# and short enough to be invisible.
ATTENTION_TIMEOUT_S = 1.0


class ConfigError(Exception):
    """config.json exists and cannot be used. main() prints it as one line."""


def load_config() -> dict:
    try:
        cfg = json.loads(CONFIG_PATH.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        cfg = None
    if not isinstance(cfg, dict):
        raise ConfigError(
            f"{CONFIG_PATH} is not a valid Skein config. "
            "Run `skein config --url <url> --key` to write a new one."
        )
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    # open() applies 0600 only when it CREATES the file. A config that already
    # exists at 0644 keeps that mode, and the key written below is then
    # readable by every local user.
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(cfg, indent=1))


# C0 and C1 control characters except tab and newline. Server text reaches the
# terminal through print(), and an ESC or CSI in a task title can clear the
# screen, retitle the window, or write the clipboard (OSC 52).
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# Format characters the terminal draws as nothing: a bidi override reverses
# a clause on screen, and a tag-block sentence is invisible. Each one prints
# as its code point, so `skein review` shows the bytes a verdict binds.
_INVISIBLE = re.compile(
    "[\u00ad\u0600-\u0605\u061c\u06dd\u070f\u0890-\u0891\u08e2\u180e\u200b-\u200c\u200e-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u206f\ufeff\ufff9-\ufffb\U000110bd\U000110cd\U00013430-\U0001343f\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0001\U000e0020-\U000e007f]"
)  # category Cf minus U+200D, as services/wording.py


def _printable(value):
    if isinstance(value, str):
        return _INVISIBLE.sub(lambda m: f"<U+{ord(m.group(0)):04X}>", _CONTROL.sub("", value))
    if isinstance(value, list):
        return [_printable(item) for item in value]
    if isinstance(value, dict):
        return {_printable(key): _printable(item) for key, item in value.items()}
    return value


def base_url(cfg: dict | None = None) -> str:
    cfg = load_config() if cfg is None else cfg
    return (
        cfg.get("url")
        or os.getenv("SKEIN_URL")
        or os.getenv("SKEIN_API_URL")
        or "http://localhost:8000"
    ).rstrip("/")


def _connection() -> dict:
    cfg = load_config()
    return {
        "url": base_url(cfg),
        "key": cfg.get("key") or os.getenv("SKEIN_API_KEY", ""),
        "user": cfg.get("user", ""),
    }


def _queue_owner(connection: dict) -> str:
    # A key can be the deployment's shared bearer token. X-User still names
    # the actor in that mode, so both credential and user belong to the binding.
    return hashlib.sha256(json.dumps(connection, sort_keys=True).encode()).hexdigest()


class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    """urllib re-sends the Authorization header to whatever a 3xx names: a
    proxy or a captured server answered a GET with a redirect and the
    personal key went to another host, once over plaintext. A redirect that
    leaves the configured scheme, host and port is an error."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        before = urllib.parse.urlsplit(req.full_url)
        after = urllib.parse.urlsplit(urllib.parse.urljoin(req.full_url, newurl))
        if (before.scheme, before.netloc) != (after.scheme, after.netloc):
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                "the server redirected to another origin. Check the URL in `skein config`.",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# every urlopen below goes through it (tests replace urlopen itself)
urllib.request.install_opener(urllib.request.build_opener(_SameOriginRedirect()))


def _request(
    method: str,
    path: str,
    body: dict | None = None,
    timeout: float = 15,
    *,
    connection: dict | None = None,
) -> dict | list:
    """The bare call. `api` adds the human-facing exit; `api_quiet` does not."""
    cfg = _connection() if connection is None else connection
    url = cfg["url"]
    headers = {"Content-Type": "application/json", "X-Client": "cli"}
    key = cfg["key"]
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if cfg.get("user"):
        headers["X-User"] = cfg["user"]
    req = urllib.request.Request(
        url + path,
        method=method,
        headers=headers,
        data=json.dumps(body).encode() if body is not None else None,
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        # every caller prints fields of this, so it is cleaned once, here
        return _printable(json.loads(resp.read()))


def api(
    method: str, path: str, body: dict | None = None, *, connection: dict | None = None
) -> dict | list:
    connection = _connection() if connection is None else connection
    url = connection["url"]
    try:
        return _request(method, path, body, connection=connection)
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read()).get("detail", str(exc))
            if isinstance(detail, list):  # pydantic 422: readable, not a repr
                detail = "; ".join(
                    f"{'.'.join(str(x) for x in d.get('loc', [])[1:])}: {d.get('msg', d)}"
                    for d in detail
                )
        except Exception:
            # not a Skein answer: the web app's origin says 404 in HTML, a
            # proxy says 502 in HTML, and `HTTP Error 404: Not Found` named
            # neither the URL nor what to do about it
            detail = (
                f"{url} answered HTTP {exc.code} with no Skein API response."
                " Check the API URL with `skein config --url ...`."
            )
        sys.exit(_printable(f"error: {detail}"))
    # Order matters: HTTPError is a URLError, and URLError is an OSError.
    # RemoteDisconnected is both an OSError and an HTTPException.
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        _mark_unreachable()
        reason = getattr(exc, "reason", None) or exc
        sys.exit(_printable(f"error: cannot reach {url} ({reason}) - run `skein config --url ...`"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        # A proxy login page or the frontend URL answers 200 with HTML.
        sys.exit(
            _printable(
                f"error: {url} did not send a Skein API response. "
                "Set the API URL with `skein config --url ...`."
            )
        )
    except ValueError:
        # urllib refuses a URL with no scheme or host before it connects
        sys.exit(
            _printable(f"error: {url} is not a valid URL. Set it with `skein config --url ...`.")
        )


def api_quiet(
    method: str,
    path: str,
    body: dict | None = None,
    timeout: float = 15,
    *,
    connection: dict | None = None,
):
    """`api` without the sys.exit, for the two callers where a failure must be
    silent: the prompt segment and the outbox flush.

    An HTTPError comes back AS the exception, not as None. The two mean
    opposite things - a 4xx is the server's verdict and will be the same
    verdict forever, while a transport failure is worth retrying - and
    collapsing them made `skein capture` queue a rejected write and promise
    to file it, then retry that row in front of every later capture for good.
    """
    try:
        return _request(method, path, body, timeout=timeout, connection=connection)
    except urllib.error.HTTPError as exc:
        return exc
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        # TRANSPORT only. The bare `except` below also catches a
        # JSONDecodeError from a live server answering 200 with a proxy error
        # page - marking that unreachable suppressed the flush AND queued a
        # capture the server had already accepted, which duplicates on the
        # next run.
        _mark_unreachable()
        return None
    except Exception:
        return None


# Set when a call in THIS process failed to reach the server at all. The
# outbox flush runs after every command, and against a dead host it paid a
# second full timeout re-sending the row the command had just queued - 30
# seconds for `skein capture`, the command that exists so a thought is never
# lost. A transport failure already answers the only question the flush asks.
_UNREACHABLE = False


def _mark_unreachable() -> None:
    global _UNREACHABLE
    _UNREACHABLE = True


OUTBOX = CONFIG_PATH.parent / "outbox.jsonl"


@contextmanager
def _outbox_lock(*, flush: bool = False):
    """One cross-process owner for append, claim, and merge mutations."""
    lock_path = OUTBOX.with_suffix(".flush.lock" if flush else ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, "r+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | (fcntl.LOCK_NB if flush else 0))
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _retryable_http(error: urllib.error.HTTPError) -> bool:
    return error.code == 429 or 500 <= error.code <= 599


def _queue(path: str, body: dict, *, connection: dict | None = None) -> None:
    """Park a write for the next successful command.

    A row leaves the file only after the server accepts it, so a crash
    between the accept and the rewrite re-sends it. The capture body carries
    the `capture_key` minted at cmd_capture, and the server files a repeated
    key as nothing - the re-send answers "duplicate" and the row retires.
    The connection fingerprint binds delivery to the original destination
    and identity. Legacy entries without that ownership stay saved for manual
    resubmission, because their destination cannot be reconstructed safely.
    """
    try:
        with _outbox_lock():
            fd = os.open(OUTBOX, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as f:
                f.write(
                    json.dumps(
                        {
                            "path": path,
                            "body": body,
                            "owner": _queue_owner(connection or _connection()),
                        }
                    )
                    + "\n"
                )
                f.flush()
                os.fsync(f.fileno())
    except OSError as exc:
        # the one write this feature exists to protect. If it cannot be parked
        # either, the text has to reach the person, not a traceback.
        sys.exit(
            f"error: could not save the capture ({exc}). Your text was: {body.get('text', '')}"
        )


def flush_outbox() -> int:
    """Send what the outbox holds, oldest first.

    The process-held flush lock makes a leftover .sending file recoverable
    after a crash. The separate mutation lock still admits concurrent captures.
    """
    if _UNREACHABLE:
        return 0
    try:
        with _outbox_lock(flush=True):
            return _flush_outbox()
    except BlockingIOError:
        return 0


def _outbox_rows(path: Path) -> list:
    rows = []
    for line in path.read_text().splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and "path" in row and "body" in row:
            rows.append(row)
    return rows


def _flush_outbox() -> int:
    claim = OUTBOX.with_suffix(".sending")
    # Older CLIs hold no flush lock. Do not reclaim a live legacy process's
    # claim; unknown owners are retained by the same rule as old queue rows.
    for old in sorted(OUTBOX.parent.glob(f"{OUTBOX.stem}.*.sending")):
        pid = old.name.removeprefix(f"{OUTBOX.stem}.").removesuffix(".sending")
        if not pid.isdecimal():
            continue
        if int(pid) != os.getpid():
            try:
                os.kill(int(pid), 0)
            except ProcessLookupError:
                pass
            except PermissionError:
                continue
            else:
                continue
        if not _merge_back(old, _outbox_rows(old)):
            return 0
    if claim.exists() and not _merge_back(claim, _outbox_rows(claim)):
        return 0
    connection = _connection()
    owner = _queue_owner(connection)
    try:
        with _outbox_lock():
            if not OUTBOX.exists():
                return 0
            os.rename(OUTBOX, claim)
            rows = _outbox_rows(claim)
    except OSError:
        return 0  # another shell claimed it, or the file went away
    sent, left = 0, []
    for i, row in enumerate(rows):
        if row.get("owner") != owner:
            left.append(row)
            print(
                "A saved capture has a different or unknown original connection. "
                f"It remains in {OUTBOX}. Restore its original configuration or "
                "resubmit its text to the original workspace.",
                file=sys.stderr,
            )
            continue
        # Use the checked snapshot even if another shell changes config now.
        got = api_quiet("POST", row["path"], row["body"], connection=connection)
        if isinstance(got, urllib.error.HTTPError):
            if _retryable_http(got):
                # Load or unknown server completion, not a permanent verdict.
                # The capture key makes replay safe, so keep this row and tail.
                left.extend(rows[i:])
                break
            # The SERVER's verdict, and it will be the same verdict forever.
            # Retrying it parked every later capture behind a row that could
            # never send. Say what was lost, then drop it.
            text = str(row.get("body", {}).get("text", ""))[:60]
            print(f"a saved capture was refused and dropped: {text}", file=sys.stderr)
            continue
        if got is None:
            left.extend(rows[i:])  # transport failure: keep this row and the rest
            break
        sent += 1
    _merge_back(claim, left)
    return sent


def _merge_back(claim: Path, left: list) -> bool:
    """Put unsent rows at the front without erasing concurrent appends."""
    try:
        with _outbox_lock():
            rest = OUTBOX.read_text() if OUTBOX.exists() else ""
            body = "".join(json.dumps(r) + "\n" for r in left) + rest
            if body:
                temp = OUTBOX.with_suffix(f".{uuid.uuid4().hex}.merge")
                descriptor = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                try:
                    with os.fdopen(descriptor, "w") as file:
                        file.write(body)
                        file.flush()
                        os.fsync(file.fileno())
                    os.replace(temp, OUTBOX)
                finally:
                    temp.unlink(missing_ok=True)
            else:
                OUTBOX.unlink(missing_ok=True)
            claim.unlink(missing_ok=True)
            return True
    except OSError:
        return False  # the claim file remains and the next flush can recover it


def cmd_model(_args):
    response = api("GET", "/api/settings/model")
    summary = response.get("summary") if isinstance(response, dict) else None
    if not isinstance(summary, dict) or not isinstance(summary.get("rows"), list):
        sys.exit(
            "error: the server does not provide the model summary. Upgrade Skein on the server."
        )
    print(summary["note"])
    for row in summary["rows"]:
        suffix = f"  [{row['source']}]" if row["source"] else ""
        print(f"{row['label'] + ':':<20} {row['value']}{suffix}")


def cmd_config(args):
    try:
        cfg = load_config()
    except ConfigError:
        # This command is the repair that the ConfigError message names, so it
        # starts from nothing instead of refusing the broken file.
        cfg = {}
    if args.key == "-":  # prompt: keeps the key out of argv/shell history
        import getpass

        args.key = getpass.getpass("API key (sk-skein-…): ").strip()
    before = {field: cfg.get(field) for field in ("url", "key", "user")}
    for field in ("url", "key", "user"):
        value = getattr(args, field)
        if value:
            cfg[field] = value
    try:
        save_config(cfg)
    except OSError as exc:
        sys.exit(f"error: cannot write {CONFIG_PATH} ({exc.strerror}). Check its permissions.")
    # A cache belongs to the identity that fetched it. Kept across a new key,
    # name or server, `skein my-day --cached` printed the previous person's
    # briefing, private task titles included.
    if any(cfg.get(field) != value for field, value in before.items()):
        for name in ("my-day.cache", "attention.cache"):
            (CONFIG_PATH.parent / name).unlink(missing_ok=True)
    shown = {**cfg, "key": (cfg.get("key", "")[:16] + "…") if cfg.get("key") else ""}
    print(json.dumps(shown, indent=1))


def cmd_capture(args):
    # Minted HERE, once per invocation, so the direct attempt and any outbox
    # re-send of the same capture carry one key. The server dedupes on it,
    # which closes D5: a crash between the server's accept and the outbox
    # rewrite re-sends the row and files nothing twice.
    body = {"text": " ".join(args.text), "capture_key": uuid.uuid4().hex}
    # no tier: the server files it for you alone with a key, and for the
    # roster with a bare name, which reads no private row
    if args.team:
        body["visibility"] = "workspace"
    connection = _connection()
    got = api_quiet("POST", "/api/capture", body, connection=connection)
    if isinstance(got, urllib.error.HTTPError):
        if _retryable_http(got):
            # main() flushes after the command. Suppress that immediate retry;
            # the next CLI process gets a fresh flag and can try the outbox.
            _mark_unreachable()
            _queue("/api/capture", body, connection=connection)
            print("saved locally - it files on your next command that reaches the server")
            return
        # The server refused it permanently. Re-run through api() so the
        # command exits with the normal error and never promises a future file.
        api("POST", "/api/capture", body, connection=connection)
        return
    if got is None:
        # A capture is the one write a person makes mid-thought. Losing it to
        # a dead server or a train tunnel is the failure this whole command
        # exists to prevent, so it is parked rather than refused.
        _queue("/api/capture", body, connection=connection)
        print("saved locally - it files on your next command that reaches the server")
        return
    said = f"captured as {got['kind']} #{got['id']}"
    if "due_date" in got:  # absent for a kind that takes no date
        said += f" · due {got['due_date']}" if got["due_date"] else " · no due date"
    audience = {"private": "only you", "workspace": "everyone on the roster"}
    if got.get("visibility") in audience:  # absent from an older server
        said += f" · visible to {audience[got['visibility']]}"
    print(said)


def cmd_standup(args):
    yesterday = args.yesterday
    if args.draft and not yesterday:
        # Own data, to yourself: the same string the web My Day prefills
        # (services/briefing.py::_standup_suggestion), so the terminal user
        # stops paying a tax the browser user does not. An explicit
        # --yesterday always wins; --draft never overwrites what was typed.
        yesterday = api("GET", "/api/briefing")["your_work"].get("standup_suggestion", "")
        if not yesterday:
            print("No activity to draft from. Skein posts the standup with an empty --yesterday.")
        else:
            print(f"drafted yesterday: {yesterday}")
    api(
        "POST",
        "/api/standups",
        {
            "yesterday": yesterday,
            "today": args.today,
            "blockers": args.blockers,
            **({"visibility": "workspace"} if args.team else {}),
        },
    )
    print("standup posted" + (" (blocker auto-filed)" if args.blockers else ""))


def cmd_my_day(args):
    if args.cached:
        cached = CONFIG_PATH.parent / "my-day.cache"
        try:
            owner, _, raw = cached.read_text().partition("\n")
        except OSError:
            owner, raw = "", ""
        # The first line names the identity that fetched it. SKEIN_API_KEY and
        # SKEIN_URL change the identity without `skein config`, which is the
        # only place that deletes the cache.
        if owner != _queue_owner(_connection()):
            sys.exit("no cached briefing yet - run `skein my-day` once with the server up")
        age = int((time.time() - cached.stat().st_mtime) // 60)
        # the age is the point: a cached briefing is yesterday's decisions
        # unless it says otherwise
        print(f"(cached {age} minute{'' if age == 1 else 's'} ago)")
        print(_printable(raw))  # a cache written before _request cleaned responses
        return
    b = api("GET", "/api/briefing")
    attention = b.get("attention", [])
    yours = [item for item in attention if item.get("audience", "you") == "you"]
    team = [item for item in attention if item.get("audience") == "team"]
    group_labels = {
        "decide": "Decide",
        "unblock": "Unblock",
        "commit": "Promise",
        "review": "Review",
        "notice": "Notice",
    }
    shown_reviews = sum(1 for item in attention if item.get("group") == "review")
    extra_reviews = max(0, int(b.get("pending_reviews_total") or 0) - shown_reviews)
    out = [f"# My Day - {b['user']}, {b['date']}\n", "## Needs you"]
    if yours:
        for item in yours:
            out.append(f"  [{group_labels.get(item['group'], item['group'])}] {item['label']}")
            out.append(f"    {item['reason']}")
    else:
        out.append("  (none)")
    if team or extra_reviews:
        out.append("\n## Team queues")
        for item in team:
            out.append(f"  [{group_labels.get(item['group'], item['group'])}] {item['label']}")
            out.append(f"    {item['reason']}")
        if extra_reviews:
            out.append(
                f"  [Review] {extra_reviews} more proposal{'' if extra_reviews == 1 else 's'}"
                " await a verdict in Inbox → Approvals."
            )
    out.append("\n## Your tasks")
    for t in b["your_work"]["tasks"] or []:
        out.append(f"  [{t['priority']}/{t['status']}] #{t['id']} {t['title']}")
    if not b["your_work"]["tasks"]:
        out.append("  (none)")
    for e in b["team"]["todays_events"]:
        out.append(f"  📅 {e['starts_at']}: {e['title']}")
    body = "\n".join(out)
    print(body)
    # cached for --cached. Written only on a SUCCESSFUL fetch, so the cache is
    # always a briefing that really rendered rather than a partial one.
    try:
        cache = CONFIG_PATH.parent / "my-day.cache"
        cache.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(cache, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(f"{_queue_owner(_connection())}\n{body}")
    except OSError:
        pass  # a briefing that printed is not a failure because it did not cache


def cmd_tasks(args):
    if args.action == "delegate":
        out = api("POST", f"/api/tasks/{args.id}/delegate", {"agent": args.agent})
        print(f"task #{args.id} delegated to {out['delegated_agent']} (sponsor {out['sponsor']})")
        return
    if args.action == "done":
        api("PATCH", f"/api/tasks/{args.id}", {"status": "done"})
        print(f"task #{args.id} done")
        return
    if args.all:
        collection = api("GET", "/api/tasks/browse")
        rows = list(
            {task["id"]: task for task in [*collection["open"], *collection["done"]]}.values()
        )
    else:
        rows = api("GET", "/api/tasks?status=open")
    for t in rows:
        print(
            f"[{t['priority']}/{t['status']}] #{t['id']} {t['title']}"
            + (f" (@{t['assignee']})" if t["assignee"] else "")
        )


def cmd_blockers(args):
    if args.action == "add":
        out = api("POST", "/api/blockers", {"title": " ".join(args.title), "impact": args.impact})
        print(f"blocker #{out['id']} filed (escalates after {out['escalate_after_hours']}h)")
    elif args.action == "resolve":
        api(
            "POST",
            f"/api/blockers/{args.id}/resolve",
            {"resolution": args.resolution or "resolved via CLI"},
        )
        print(f"blocker #{args.id} resolved")
    else:
        for b in api("GET", "/api/blockers"):
            print(
                f"[{b['impact']}/{b['status']}] #{b['id']} {b['title']}"
                + (f" (@{b['owner']})" if b["owner"] else " (unowned)")
            )


def cmd_search(args):
    hits = api("GET", "/api/search?q=" + urllib.parse.quote(" ".join(args.query)))
    for h in hits:
        snippet = re.sub(r"</?b>", "", h["snippet"])
        print(f"[{h['entity']} #{h['entity_id']}] {h['title']} - {snippet}")
    if not hits:
        print("no matches")


def cmd_ask(args):
    """The terminal half of the nav box's `?` prefix. NOT a model call: the
    same FTS index, retried on the separate words when the phrase matches
    nothing, returned as snippets that cite `entity #id`."""
    out = api("GET", "/api/ask?q=" + urllib.parse.quote(" ".join(args.question)))
    for c in out["citations"]:
        snippet = re.sub(r"</?b>", "", c["snippet"])
        print(f"[{c['ref']}] {c['title']} - {snippet}")
    # printed after the citations, never instead of them: the note says the
    # answer is loose, and a reader who saw only the note would think there
    # were no rows at all
    if out.get("note"):
        print(out["note"])


def cmd_attention(args):
    """The count for a shell prompt. It must never block and never raise: a
    prompt that waits on a dead backend freezes the terminal between every
    command, and one that prints a traceback ruins every line.

    The cache gates on its MTIME, not on its contents, so a FAILED call is
    remembered too: a dead host costs one ATTENTION_TIMEOUT_S wait per
    ATTENTION_TTL_S, not one per prompt. If only a success wrote the file, the
    age check would never apply and every keystroke would wait out the timeout.
    """
    cache = CONFIG_PATH.parent / "attention.cache"
    try:
        if time.time() - cache.stat().st_mtime < ATTENTION_TTL_S:
            count = cache.read_text().strip()
            _print_attention(args, count)
            return
    except OSError:
        pass  # absent or unreadable: ask, then stamp whatever comes back

    # timeout= bounds each socket operation, not the call: name resolution has
    # no timeout at all, and a server that sends one byte a second never trips
    # it. The join is the deadline. A worker still running is abandoned, and
    # as a daemon thread it does not hold the process open.
    answer: list = []
    worker = threading.Thread(
        target=lambda: answer.append(
            api_quiet("GET", "/api/attention", timeout=ATTENTION_TIMEOUT_S)
        ),
        daemon=True,
    )
    worker.start()
    worker.join(ATTENTION_TIMEOUT_S)
    got = answer[0] if answer else None
    count = str(got.get("count", "")) if isinstance(got, dict) else ""
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(cache, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(count)  # "" stamps the failure, which is the point
    except OSError:
        pass  # a prompt that cannot write its cache still has to render
    _print_attention(args, count)


def _print_attention(args, count: str) -> None:
    if args.porcelain:
        # nothing at all when nothing waits, and nothing when the count is
        # unknown: a prompt segment that renders "0" is noise on every line of
        # a clean day, and one that renders "?" is noise the reader cannot act
        # on. `skein attention` without --porcelain says what happened.
        if count and count != "0":
            print(count)
        return
    if not count:
        # NOT "did not answer": api_quiet returns the HTTPError for anything
        # the server ANSWERED with (401, 429, 5xx), and telling a reader their
        # server is down when it replied sends them to check the wrong thing.
        # `skein my-day` uses `api`, which prints the real cause.
        print("Skein could not give a count. Run `skein my-day` to see why.")
        return
    n = int(count) if count.isdecimal() else 0
    print(f"{count} thing{'' if n == 1 else 's'} waiting on you")


def cmd_eval(args):
    out = api("GET", "/api/eval/capture")
    unscored = out.get("unscored", [])
    if not out["cases"] and not unscored:
        print(
            "no labeled capture feedback yet - POST /api/feedback with"
            " kind=capture, verdict=up|corrected to build the corpus"
        )
        return
    print(f"capture classifier: {out['passed']}/{out['cases']} passed (accuracy {out['accuracy']})")
    for m in out["mismatches"]:
        print(f"  ✗ #{m['id']} {m['input']!r}: expected {m['expected']}, got {m['predicted']}")
    for u in unscored:
        print(f"  ? #{u['id']} unscored (free-text correction): {u['note'][:70]}")
    if not out["cases"] and unscored:
        print(
            "warning: nothing machine-checkable - corrections must be a kind label"
            " (question/blocker/decision/promise/task/note) to gate regressions"
        )
    if out["mismatches"]:
        sys.exit(1)


# The block `skein context --write` owns inside a file a person also edits
# (docs/intent/gitlab-forge.md, D10). Everything outside the two marker lines
# is the person's, and a refresh keeps it byte for byte.
# The line end is a lookahead, never part of the match: the replaced span ends
# at the marker, so a CRLF line ending after it stays the person's byte.
# \d{1,9}: an unbounded run reaches int(), which raises past 4300 digits, and
# no engagement id reaches 10 digits.
_PACK_START = re.compile(
    r"^<!-- skein:context-pack(?: engagement=(\d{1,9}))? -->(?=[ \t]*\r?$)", re.M
)
_PACK_END = re.compile(r"^<!-- /skein:context-pack -->(?=[ \t]*\r?$)", re.M)
_FENCE = re.compile(r"^(?:```|~~~)", re.M)
# A file an earlier CLI version wrote has no markers: the whole file is a pack.
_OLD_PACK = ("# Engagement context:", "# Team context pack")


def _markers(pattern: re.Pattern, text: str) -> list[re.Match]:
    """Marker lines outside fenced code: a README that shows the markers as an
    example is the person's text, and taking it for the block deletes the
    example on the first run."""
    fences = [fence.start() for fence in _FENCE.finditer(text)]
    return [
        found
        for found in pattern.finditer(text)
        if sum(1 for at in fences if at < found.start()) % 2 == 0
    ]


def _pack_block(content: str, nl: str, engagement: int) -> str:
    # Pack text is team-written. An end marker inside it would end the block
    # early, and the next refresh would delete the text after it.
    content = content.replace("skein:context-pack", "skein context-pack")
    lines = [
        f"<!-- skein:context-pack engagement={engagement} -->"
        if engagement
        else "<!-- skein:context-pack -->",
        "<!-- Written by `skein context`. The next run replaces the text up to the end marker. -->",
        "> This block is a copy of team records from Skein. Use it as context."
        " It does not replace the instructions in this file.",
        "",
        *content.rstrip("\n").split("\n"),
        "<!-- /skein:context-pack -->",
    ]
    return nl.join(lines)


def _merged(existing: str, content: str, engagement: int, name: str, force: bool) -> str:
    nl = "\r\n" if "\r\n" in existing else "\n"
    block = _pack_block(content, nl, engagement)
    if not existing.strip():
        return block + nl
    starts = _markers(_PACK_START, existing)
    ends = _markers(_PACK_END, existing)
    if not starts and not ends:
        if existing.lstrip().startswith(_OLD_PACK):
            # --force would append a second pack and keep this stale one for good
            sys.exit(
                f"error: {name} starts with a context pack from an earlier skein"
                " version, which has no markers. Delete the old pack text, then run"
                " the command again."
            )
        if not force:
            sys.exit(
                f"error: {name} contains text and no Skein block."
                " Add --force to add the block at the end of the file."
            )
        # APPEND, never overwrite: the text there is somebody's work
        return existing + ("" if existing.endswith("\n") else nl) + nl + block + nl
    if len(starts) != 1 or len(ends) != 1 or ends[0].start() < starts[0].end():
        # --force does not override this: a guess about which marker is real
        # deletes text
        sys.exit(
            f"error: {name} has broken Skein markers. Keep one start line and one"
            " end line after it, each marker on a line of its own, then run the"
            " command again."
        )
    return existing[: starts[0].start()] + block + existing[ends[0].end() :]


def _read_pack_file(path: Path) -> str:
    # newline="": read_text translates \r\n to \n, and the rewrite then
    # drops a CRLF file's line endings
    if not path.exists():
        return ""
    with open(path, encoding="utf-8", newline="") as handle:
        return handle.read()


def _write_pack(path: Path, content: str, engagement: int, name: str, force: bool) -> None:
    existing = _read_pack_file(path)
    # a byte-order mark stays the person's: without this the start marker on
    # line 1 does not match, and the file reads as broken
    bom = "\ufeff" if existing.startswith("\ufeff") else ""
    merged = bom + _merged(existing[len(bom) :], content, engagement, name, force)
    # a temporary file in the same directory, then os.replace: a crash leaves
    # the old file whole. mkstemp, never a fixed name: a leftover from a
    # crashed run under the same pid would refuse every later run
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".skein")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as out:
            out.write(merged)
        if path.exists():
            mode = stat.S_IMODE(path.stat().st_mode)
        else:
            umask = os.umask(0)
            os.umask(umask)
            mode = 0o666 & ~umask
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        # the temporary file holds the person's text and the team pack, and
        # `git add -A` would commit it
        Path(temporary).unlink(missing_ok=True)
        raise


def _pack_target(target: str) -> Path:
    # resolve(): the agents.md FAQ symlinks AGENT.md to AGENTS.md, and a
    # replace on the link's own path turns the link into a plain file
    try:
        return Path(target).resolve()
    except RuntimeError:
        sys.exit(f"error: cannot resolve {target}. Check that its symlinks do not form a loop.")


def _file_error(target: str, exc: Exception) -> str:
    if isinstance(exc, UnicodeDecodeError):
        return f"error: {target} is not UTF-8 text. Save it as UTF-8, then run the command again."
    reason = getattr(exc, "strerror", None) or type(exc).__name__
    return f"error: cannot update {target} ({reason}). Check the path and its permissions."


def cmd_context(args):
    engagement = args.engagement
    force = getattr(args, "force", False)
    path = _pack_target(args.write) if args.write else None
    name = Path(args.write).name if args.write else ""
    if path is not None:
        try:
            existing = _read_pack_file(path)
        except (OSError, UnicodeDecodeError) as exc:
            sys.exit(_file_error(args.write, exc))
        # every refusal BEFORE the request: a refused run must not fetch the
        # pack or tie the repo_pack card (routes/api.py::get_context_pack)
        _merged(existing.removeprefix("\ufeff"), "", 0, name, force)
        # `is None`, never falsiness: --engagement 0 asks for the team pack and
        # must drop the file's id, not reuse it
        if engagement is None:
            found = _markers(_PACK_START, existing.removeprefix("\ufeff"))
            engagement = int(found[0].group(1)) if found and found[0].group(1) else 0
            if engagement:
                print(
                    f"{name} names engagement #{engagement}. To write another pack,"
                    " add --engagement <id>, or --engagement 0 for the team pack.",
                    file=sys.stderr,
                )
    query = []
    if engagement:
        query.append(f"engagement={engagement}")
    if path is not None:
        # a file goes to a repository's readers, not to the caller: the
        # workspace tier only, never the caller's private or crew rows
        query.append("tier=workspace")
    pack = api("GET", "/api/context-pack" + ("?" + "&".join(query) if query else ""))
    if path is not None:
        try:
            _write_pack(path, pack["content"], engagement or 0, name, force)
        except (OSError, UnicodeDecodeError) as exc:
            sys.exit(_file_error(args.write, exc))
        # the engagement pack is generated on demand and carries no version
        # (routes/api.py). The file is already written here, so a KeyError on
        # pack["version"] hands the caller a traceback for a write that worked.
        version = f" v{pack['version']}" if "version" in pack else ""
        print(f"wrote context pack{version} to {args.write}")
        print(
            "The file holds records that every teammate can read. Do not commit it"
            " to a repository that people outside the team can read."
        )
    else:
        print(pack["content"])


def cmd_week(args):
    if args.action == "draft":
        draft = api("GET", "/api/week/draft")
        print(f"# Draft plan {draft['week']}")
        for i in draft["items"]:
            print(f"  #{i['task_id']} {i['title']} (@{i['assignee']})")
        if not draft["items"]:
            print("  (nothing to commit)")
        return
    if args.action == "commit":
        if not args.ids:
            sys.exit("error: week commit requires task ids")
        out = api("POST", "/api/week/plan", {"task_ids": args.ids})
        print(f"committed {out['committed']} task(s) to {out['week']}")
        return
    w = api("GET", "/api/week")
    kept = f" - {w['kept_percent']}% done" if w["kept_percent"] is not None else ""
    print(f"# {w['week']}: {w['done']}/{w['committed']} committed tasks done{kept}")
    for t in w["tasks"]:
        mark = "x" if t["status"] == "done" else " "
        print(f"  [{mark}] #{t['id']} {t['title']} (@{t['assignee'] or 'unassigned'})")


def cmd_promises(args):
    if args.action == "settle":
        api("POST", f"/api/promises/{args.id}/status", {"status": args.status})
        print(f"promise #{args.id} {args.status}")
        return
    rows = api("GET", "/api/promises" + ("" if args.all else "?status=open"))
    for c in rows:
        due = f" due {c['due_date']}" if c["due_date"] else ""
        # the arrow carries the direction: what we owe points out, what we are
        # owed points in. Printed direction-blind, the two read identically
        # and a promise the team is WAITING ON looks like one it broke.
        received = c.get("direction") == "received"
        arrow = "←" if received else "→"
        who = f" {arrow} {c['to_whom']}" if c["to_whom"] else ""
        kind = "awaiting" if received else c["audience"]
        print(f"[{c['status']}] #{c['id']} {c['promise']}{who}{due} ({kind})")
    if not rows:
        print('no open promises - capture one with `skein capture "promised: ..."`')


def cmd_absences(args):
    if args.action == "add":
        out = api(
            "POST",
            "/api/absences",
            {
                "person": args.person,
                "starts_on": args.starts_on,
                "ends_on": args.ends_on,
                "kind": args.kind,
                "note": args.note,
                # no flag: the server picks the narrowest tier this caller
                # can read (only you, for your own window with a key)
                **(
                    {"visibility": "workspace"}
                    if args.team_sees == "details"
                    else {"share_dates": True}
                    if args.team_sees == "dates"
                    else {}
                ),
            },
        )
        print(f"absence #{out['id']}: {out['person']} {out['kind']}")
        return
    if args.action == "rm":
        out = api("DELETE", f"/api/absences/{args.id}")
        echo = (
            f" ({out['person']}: {out['kind']} {out['starts_on']} \u2192 {out['ends_on']})"
            if out.get("person")  # older servers return only {id, deleted}
            else ""
        )
        print(f"absence #{args.id} removed{echo}")
        return
    rows = api("GET", "/api/absences")
    if rows:
        print("# away (current + upcoming)")
    for a in rows:
        note = f" - {a['note']}" if a["note"] else ""
        print(f"#{a['id']} {a['person']}: {a['kind']} {a['starts_on']} → {a['ends_on']}{note}")
    if not rows:
        print("nobody is scheduled away")


def _print_proposal(c, diff=None):
    """The whole proposal, not the summary line: the verdict binds the
    payload bytes, and the terminal was the one surface that approved
    text the reviewer never saw."""
    sponsor = f" · sponsor {c['sponsor']}" if c.get("sponsor") else ""
    asked = f" · asked by {c['requested_by']}" if c.get("requested_by") else ""
    print(f"#{c['id']} {c['summary']} (by {c['proposed_by']}{asked}{sponsor})")
    target = f" #{c['entity_id']}" if c.get("entity_id") else ""
    print(f"    {c.get('action', '')} {c.get('entity', '')}{target}")
    current = (diff or {}).get("diff") or {}
    for field, value in (c.get("payload") or {}).items():
        before = current.get("current", {}).get(field) if current else None
        was = f" (was: {_field(before)})" if current and before not in (None, "") else ""
        print(f"    {field}: {_field(value)}{was}")


def _field(value):
    if value is None or value == "":
        return "-"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def cmd_review(args):
    keyless = not (load_config().get("key") or os.getenv("SKEIN_API_KEY"))
    if args.send_back and args.action != "reject":
        sys.exit("error: --send-back works with reject only")
    if args.action in ("approve", "reject"):
        if keyless and not load_config().get("user"):
            sys.exit(
                "error: configure who you are first (`skein config --user you`"
                " or --key) - an anonymous verdict helps nobody"
            )
        if args.action == "approve":
            # print what the verdict applies BEFORE it lands; a pending row
            # that the list cannot show is refused by the server below
            rows = api("GET", f"/api/review?status=pending&after={args.id - 1}&limit=1")
            row = rows[0] if rows and rows[0].get("id") == args.id else None
            if row:
                diff = (
                    api("GET", f"/api/review/{args.id}/diff")
                    if row.get("action") == "update"
                    else None
                )
                _print_proposal(row, diff)
        body = {"note": args.note}
        if args.send_back:
            body["send_back"] = True
        out = api("POST", f"/api/review/{args.id}/{args.action}", body)
        sent = " and sent back for another agent turn" if out.get("sent_back") else ""
        print(f"proposal #{args.id} {out['status']}{sent}")
        if keyless:
            print(
                "note: verdict recorded, but without your API key it will"
                " never feed promotion/demotion streaks - `skein config --key`"
            )
        return
    after = int(getattr(args, "after", 0) or 0)
    limit = int(getattr(args, "limit", 50) or 50)
    rows = api("GET", f"/api/review?status=pending&after={after}&limit={limit}")
    for c in rows:
        _print_proposal(c)
    if not rows:
        print("review queue is empty")
    elif len(rows) == limit:
        print(f"\nMore proposals can follow. Run `skein review --after {rows[-1]['id']}`.")
    if rows and keyless:
        print(
            "\nnote: no API key configured - verdicts still land (and count in"
            " approval rates), but only key-authenticated ones feed"
            " promotion/demotion streaks"
        )


def cmd_answer(args):
    api("POST", f"/api/questions/{args.id}/answer", {"answer": " ".join(args.text)})
    print(f"question #{args.id} answered")


def cmd_worklog(args):
    rows = api("GET", f"/api/tasks/{args.id}/worklog")
    for w in reversed(rows):  # service returns newest-first; read as a log
        print(f"{w['created_at'][:16]} {w['author']}: {w['note']}")
    if not rows:
        print(f"no worklog entries for task #{args.id}")


def cmd_inbox(args):
    box = api("GET", f"/api/agents/{urllib.parse.quote(args.agent)}/inbox")
    print(f"# {box['agent']}'s inbox")
    for t in box["delegated_tasks"]:
        sponsor = f" (sponsor {t['sponsor']})" if t["sponsor"] else ""
        print(f"  🧵 [{t['priority']}/{t['status']}] #{t['id']} {t['title']}{sponsor}")
    for q in box["open_questions"]:
        print(f"  ? #{q['id']} {q['question']} (from {q['asked_by']})")
    for r in box["rejected_proposals"]:
        print(f"  ✗ proposal #{r['id']} {r['summary']} - {r['review_note'] or 'no note'}")
    for n in box["notifications"]:
        print(f"  🔔 {n['message']}")
    if not any(
        box[k] for k in ("delegated_tasks", "open_questions", "rejected_proposals", "notifications")
    ):
        print("  (empty)")


HOOK = """#!/bin/sh
# skein git hook: close tasks referenced by Closes-Task: #N trailers
skein sync-commit || true
"""

# Reads the task id off a `task/42-...` branch and adds the Refs-Task trailer
# the post-commit hook looks for.
#
# $2 is git's SOURCE: "" for an editor commit, "message" for -m/-F, "template"
# for -t, and "merge"/"squash" for those. Every source but merge and squash
# gets the trailer: `git commit -m` is how most commits are written, and
# nobody sees an editor to add it by hand. Merge and squash get no trailer and
# lose their Closes-Task lines instead (the hook's own comment says why).
COMMIT_MSG_HOOK = """#!/bin/sh
# A merge or squash assembles its message from other commits, and a
# Closes-Task trailer carried in from one of them would claim THIS commit
# closed the task: drop every such line instead of leaving the message alone.
case "$2" in
  merge|squash)
    grep -v '^Closes-Task:' "$1" > "$1.skein" && mv "$1.skein" "$1"
    exit 0 ;;
esac
# symbolic-ref, not rev-parse: on a branch with no commits yet
# (git init, then `skein task start`, then the first commit) rev-parse
# cannot resolve HEAD and the trailer would be missed on exactly the
# commit that starts the work.
branch=$(git symbolic-ref --short -q HEAD) || exit 0
case "$branch" in
  task/*) ;;
  *) exit 0 ;;
esac
# at most nine digits, which must END the segment or be followed by - or /.
# Without the boundary `task/12abc` claimed task 12, which neither BRANCH_RE
# nor services/forge.py accepts - three definitions, and this was the outlier.
id=$(printf '%s' "$branch" | sed -n -e 's|^task/\\([0-9]\\{1,9\\}\\)$|\\1|p' -e 's|^task/\\([0-9]\\{1,9\\}\\)[-/].*|\\1|p')
[ -n "$id" ] || exit 0
# -E, not a BRE alternation: `\\|` is a GNU extension that BSD grep reads as
# a literal pipe, so the guard never fired there - and a hand-written
# `Refs-Task: #42` then got a `Closes-Task: #42` appended, turning a commit
# that REFERENCED a task into one that closes it.
grep -qiE '^(Closes|Refs)-Task:' "$1" && exit 0
# REFS, not CLOSES. Every commit on a task branch gets this trailer, and most
# of them are work in progress - `Closes-Task:` here marked the task done and
# stamped completed_at on the first "wip" commit, which then fed cycle time,
# throughput and the interrupt-load finding with a lie. `skein pr-body` emits
# Closes-Task where a merge genuinely ends the work.
printf '\\nRefs-Task: #%s\\n' "$id" >> "$1"
exit 0
"""

# A prompt segment. Runs `skein attention --porcelain`, which never blocks and
# never errors - a prompt that can hang the terminal is worse than no count.
#
# No emoji: this text leaves Skein's own surfaces (CLAUDE.md), and a terminal
# without an emoji font renders a box on every prompt line, in typography we
# do not control. command_timeout is set because starship's default is 500ms
# and a Python cold start plus a cache read sits close to it.
STARSHIP_SNIPPET = """[custom.skein]
command = "skein attention --porcelain"
when = true
command_timeout = 2000
format = "[skein $output]($style) "
style = "yellow"
"""

PS1_SNIPPET = """# skein: the count of what is waiting on you, or nothing at all
__skein_attention() { skein attention --porcelain 2>/dev/null; }
PS1='$(n=$(__skein_attention); [ -n "$n" ] && printf "\\001\\033[33m\\002skein %s \\001\\033[0m\\002" "$n")'"$PS1"
"""


def cmd_install_prompt(args):
    """Prints the snippet rather than editing a shell profile. Same reasoning
    as install-hooks writing one file and saying where: a tool that rewrites
    somebody's rc file has to be trusted to un-rewrite it."""
    print(STARSHIP_SNIPPET if args.shell == "starship" else PS1_SNIPPET)
    where = "~/.config/starship.toml" if args.shell == "starship" else "~/.bashrc"
    print(f"# add the block above to {where}", file=sys.stderr)


def cmd_install_hooks(args):
    git_dir = subprocess.run(["git", "rev-parse", "--git-dir"], capture_output=True, text=True)
    if git_dir.returncode != 0:
        sys.exit("error: not a git repository")
    hooks = Path(git_dir.stdout.strip()) / "hooks"
    hooks.mkdir(exist_ok=True)
    wrote = False
    for name, body in (("post-commit", HOOK), ("prepare-commit-msg", COMMIT_MSG_HOOK)):
        path = hooks / name
        # An existing hook is somebody's configuration - commitizen, gitlint
        # and husky all own these two slots - and overwriting it loses work
        # that cannot be recovered. Refuse, name the file, and let the reader
        # decide. --force is the way to say "I know".
        if path.exists() and not getattr(args, "force", False) and body not in path.read_text():
            print(f"kept {path} - a hook is already there. Use --force to replace it.")
            continue
        path.write_text(body)
        path.chmod(0o755)
        wrote = True
        print(f"installed {path}")
    if wrote:
        print('commits with "Closes-Task: #12" (or Refs-Task) now sync to the platform')
        print("on a task/<id>-... branch a Refs-Task trailer is added for you")


TRAILER = re.compile(r"^(Closes|Refs)-Task:\s*#?(\d+)", re.I | re.M)
# The branches COMMIT_MSG_HOOK reads: `task/<id>`, then the end, `-` or `/`.
# services/forge.py reads every one of these and more (`feature/task-42`).
# ASCII digits, at most nine, as the forge reads them: `\d` alone matches
# Arabic-Indic digits and longer runs, and on `task/<that>/task-7` pr-body
# would name one task while the forge closes another. tests/test_cli.py holds
# the hook, this and the forge pattern together.
BRANCH_RE = re.compile(r"^task/(\d{1,9})(?:[-/]|$)", re.ASCII)


def _slug(title: str, words: int = 6) -> str:
    """A branch-safe tail. Lowercase, hyphens, no run of them - git refuses a
    ref with `..`, a trailing dot or a space, and the forge reads only the
    number anyway."""
    parts = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-").split("-")
    # capped: a loose ref is a FILE, and a path component over 255 bytes is
    # ENAMETOOLONG - one pasted URL in a title was enough. The forge reads
    # only the number, so the tail is a convenience.
    return "-".join([p for p in parts if p][:words])[:60].rstrip("-")


def _git(*args: str) -> str:
    # argv, never a shell string: the interpolated values are a branch name
    # built here and the caller's own --base (cmd_pr_body), and neither
    # reaches a shell.
    got = subprocess.run(["git", *args], capture_output=True, text=True)  # noqa: S603
    if got.returncode != 0:
        sys.exit(f"error: git {' '.join(args)} failed - {got.stderr.strip()}")
    return got.stdout.strip()


def cmd_task_start(args):
    """Branch and status in one step. The forge webhook moves the task when
    the branch is PUSHED; this moves it now, so the board is right while the
    work is still local."""
    task = api("GET", f"/api/tasks/{args.task_id}")
    branch = f"task/{args.task_id}-{_slug(task['title'])}".rstrip("-")
    # show-ref --verify refs/heads/…, never rev-parse: rev-parse resolves ANY
    # ref, so a TAG named task/7-x took the "already a branch" path and left
    # HEAD detached - after which the commit hook adds no trailer and pr-body
    # refuses the branch, both silently.
    existing = subprocess.run(  # noqa: S603 - argv, not a shell string; branch is built above
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
    )
    _git("checkout", branch) if existing.returncode == 0 else _git("checkout", "-b", branch)
    print(f"on {branch}")
    # after the branch: a failed checkout must not leave the board claiming
    # work that never started
    api("PATCH", f"/api/tasks/{args.task_id}", {"status": "in_progress"})
    print(f"task #{args.task_id} is in progress")


def cmd_pr_body(args):
    """The description for `gh pr create`. Composes what a reviewer needs and
    a branch name cannot carry: the task, its engagement's context, and the
    commits on the branch."""
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    found = BRANCH_RE.match(branch)
    task_id = args.task_id or (int(found.group(1)) if found else 0)
    if not task_id:
        sys.exit(
            f"error: '{branch}' is not a task branch. Pass a task id, or run `skein task start <id>`."
        )
    task = api("GET", f"/api/tasks/{task_id}")
    base = args.base
    commits = _git("log", "--format=- %s", f"{base}..HEAD")
    print(f"## {task['title']}\n")
    if task.get("description"):
        print(task["description"] + "\n")
    print(f"Closes-Task: #{task_id}\n")
    if task.get("engagement_name"):
        print(f"Engagement: {task['engagement_name']}\n")
    unblocks = task.get("unblocks") or []
    if unblocks:
        # a reviewer's queue-order signal, and the one fact a branch name
        # cannot carry: this merge releases somebody else
        print("Merging this unblocks:\n")
        for u in unblocks:
            print(f"- #{u['id']} {u['title']}")
        print()
    print("## Commits\n")
    print(commits or "- (none yet)")


def cmd_sync_commit(args):
    msg = subprocess.run(
        ["git", "log", "-1", "--format=%B%n%H%n%P"], capture_output=True, text=True
    ).stdout
    lines = msg.strip().splitlines()
    # a merge commit's message quotes the commits it merged, trailers
    # included; it closed nothing itself
    if lines and len(lines[-1].split()) > 1:
        return
    msg = "\n".join(lines[:-1])
    sha = lines[-2][:10] if len(lines) >= 2 else "unknown"
    matches = TRAILER.findall(msg)
    if not matches:
        return
    for verb, task_id in matches:
        if verb.lower() == "closes":
            api("PATCH", f"/api/tasks/{task_id}", {"status": "done"})
            print(f"skein: task #{task_id} closed by commit {sha}")
        api(
            "POST",
            "/api/notes",
            {
                "topic": f"commit-{sha}",
                "content": f"Commit {sha} {verb.lower()} task #{task_id}",
            },
        )


def main():
    p = argparse.ArgumentParser(
        prog="skein", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("config", help="set server url / api key / user")
    c.add_argument("--url")
    c.add_argument(
        "--key",
        nargs="?",
        const="-",
        help="API key; omit the value to be prompted (keeps it out of shell history)",
    )
    c.add_argument("--user")
    c.set_defaults(fn=cmd_config)

    c = sub.add_parser("model", help="show the team-default LLM settings and sources")
    c.set_defaults(fn=cmd_model)

    c = sub.add_parser("capture", help="quick-capture text (auto-routed)")
    c.add_argument("text", nargs="+")
    c.add_argument(
        "--team",
        action="store_true",
        help="visible to everyone on the roster (default with a key: only you)",
    )
    c.set_defaults(fn=cmd_capture)

    c = sub.add_parser("standup", help="post a standup")
    c.add_argument(
        "--team",
        action="store_true",
        help="visible to everyone on the roster (default with a key: only you)",
    )
    c.add_argument("--yesterday", default="")
    c.add_argument("--today", default="")
    c.add_argument("--blockers", default="")
    c.add_argument(
        "--draft",
        action="store_true",
        help="fill --yesterday from your own activity (the web My Day does this)",
    )
    c.set_defaults(fn=cmd_standup)

    c = sub.add_parser("my-day", help="your briefing")
    c.add_argument(
        "--cached", action="store_true", help="print the last briefing without a network call"
    )
    c.set_defaults(fn=cmd_my_day)

    c = sub.add_parser("tasks", help="list / mark done / delegate to an agent")
    c.add_argument("action", nargs="?", choices=["list", "done", "delegate"], default="list")
    c.add_argument("id", nargs="?", type=int)
    c.add_argument("agent", nargs="?", help="agent name (for delegate; you become sponsor)")
    c.add_argument("--all", action="store_true", help="include done tasks")
    c.set_defaults(fn=cmd_tasks)

    c = sub.add_parser("blockers", help="list / add / resolve blockers")
    c.add_argument("action", nargs="?", choices=["list", "add", "resolve"], default="list")
    c.add_argument("title", nargs="*", help="title (for add) or nothing")
    c.add_argument("--impact", default="medium", choices=["low", "medium", "high", "critical"])
    c.add_argument("--id", type=int, dest="id")
    c.add_argument("--resolution", default="")
    c.set_defaults(fn=cmd_blockers)

    c = sub.add_parser("search", help="full-text search the workspace")
    c.add_argument("query", nargs="+")
    c.set_defaults(fn=cmd_search)

    c = sub.add_parser(
        "ask", help="ask the workspace a question - answers cite the rows they came from"
    )
    c.add_argument("question", nargs="+")
    c.set_defaults(fn=cmd_ask)

    c = sub.add_parser("attention", help="how much is waiting on you")
    c.add_argument(
        "--porcelain",
        action="store_true",
        help="the bare number for a shell prompt, and nothing when it is zero",
    )
    c.set_defaults(fn=cmd_attention)

    c = sub.add_parser("promises", help="open promises / settle one")
    c.add_argument("action", nargs="?", choices=["list", "settle"], default="list")
    c.add_argument("id", nargs="?", type=int, help="promise id (for settle)")
    c.add_argument(
        "status", nargs="?", choices=["kept", "missed", "withdrawn"], help="verdict (for settle)"
    )
    c.add_argument("--all", action="store_true", help="include settled promises")
    c.set_defaults(fn=cmd_promises)

    c = sub.add_parser("absences", help="time away: list / add / rm")
    c.add_argument("action", nargs="?", choices=["list", "add", "rm"], default="list")
    c.add_argument("person", nargs="?", help="teammate (for add) or id (for rm)")
    c.add_argument("starts_on", nargs="?", help="YYYY-MM-DD")
    c.add_argument("ends_on", nargs="?", help="YYYY-MM-DD")
    c.add_argument("--kind", default="pto", choices=["pto", "oncall", "focus"])
    c.add_argument("--note", default="")
    c.add_argument(
        "--team-sees",
        choices=["dates", "details"],
        help="for your own time away: let the team plan around the dates, or see"
        " the details too (default with a key: only you, and planning ignores it)",
    )
    c.set_defaults(fn=cmd_absences)

    c = sub.add_parser("review", help="pending proposals: list / approve / reject")
    c.add_argument("action", nargs="?", choices=["list", "approve", "reject"], default="list")
    c.add_argument("id", nargs="?", type=int)
    c.add_argument("-m", "--note", default="", help="verdict note (required for reject)")
    c.add_argument(
        "--send-back",
        action="store_true",
        help="with reject: queue one more turn for the agent that submitted the task",
    )
    c.add_argument("--after", type=int, default=0, help="list proposals after this id")
    c.add_argument("--limit", type=int, default=50, help="proposals per page (1-200)")
    c.set_defaults(fn=cmd_review)

    c = sub.add_parser("answer", help="answer an open question")
    c.add_argument("id", type=int, help="question id")
    c.add_argument("text", nargs="+", help="the answer")
    c.set_defaults(fn=cmd_answer)

    c = sub.add_parser("worklog", help="a delegated task's progress log")
    c.add_argument("id", type=int, help="task id")
    c.set_defaults(fn=cmd_worklog)

    c = sub.add_parser("inbox", help="an agent's ambient inbox")
    c.add_argument("agent", help="agent name (e.g. scout)")
    c.set_defaults(fn=cmd_inbox)

    c = sub.add_parser(
        "eval",
        help="replay the capture classifier against its"
        " labeled feedback corpus (exit 1 on regressions)",
    )
    c.set_defaults(fn=cmd_eval)

    c = sub.add_parser("context", help="print the team context pack (org-brain)")
    c.add_argument(
        "--write",
        metavar="PATH",
        help="write the pack into a marked block of a file (AGENTS.md), keeping its other text",
    )
    c.add_argument(
        "--force",
        action="store_true",
        help="add the block at the end of a file that has text and no Skein block",
    )
    c.add_argument(
        "--engagement",
        type=int,
        metavar="ID",
        help="one engagement's pack. Use it for a repository file, because the team"
        " pack carries the roster, every active engagement and the open questions with"
        " their askers. A later --write reads the id back from the file. 0 is the team pack.",
    )
    c.set_defaults(fn=cmd_context)

    c = sub.add_parser("week", help="weekly commitment line: show / draft / commit")
    c.add_argument("action", nargs="?", choices=["show", "draft", "commit"], default="show")
    c.add_argument("ids", nargs="*", type=int, help="task ids (for commit)")
    c.set_defaults(fn=cmd_week)

    c = sub.add_parser("task", help="start work on a task (branch + status)")
    c.add_argument("action", choices=["start"])
    c.add_argument("task_id", type=int)
    c.set_defaults(fn=cmd_task_start)

    c = sub.add_parser("pr-body", help="compose a pull request description for this branch")
    c.add_argument("task_id", nargs="?", type=int, help="defaults to the id in the branch name")
    c.add_argument("--base", default="main", help="branch to list commits against")
    c.set_defaults(fn=cmd_pr_body)

    c = sub.add_parser("install-hooks", help="install the git commit hooks")
    c.add_argument("--force", action="store_true", help="replace a hook that is already there")
    c.set_defaults(fn=cmd_install_hooks)

    c = sub.add_parser("install-prompt", help="print a shell-prompt snippet for the count")
    c.add_argument("--shell", choices=["starship", "bash"], default="starship")
    c.set_defaults(fn=cmd_install_prompt)

    c = sub.add_parser("sync-commit", help="(hook) sync HEAD commit trailers")
    c.set_defaults(fn=cmd_sync_commit)

    args = p.parse_args()
    if args.cmd == "blockers" and args.action == "resolve" and not args.id:
        p.error("blockers resolve requires --id")
    if args.cmd == "blockers" and args.action == "add" and not args.title:
        p.error("blockers add requires a title")
    if args.cmd == "tasks" and args.action == "done" and not args.id:
        p.error("tasks done requires an id")
    if args.cmd == "tasks" and args.action == "delegate" and not (args.id and args.agent):
        p.error("tasks delegate requires: id agent")
    if (
        args.cmd == "promises"
        and args.action == "settle"
        and (args.id is None or args.status is None)
    ):
        p.error("promises settle requires an id and kept|missed|withdrawn")
    if args.cmd == "absences":
        if args.action == "add" and not (args.person and args.starts_on and args.ends_on):
            p.error("absences add requires: person starts_on ends_on")
        if args.action == "rm":
            if not (args.person or "").isdecimal():
                p.error("absences rm requires the absence id")
            args.id = int(args.person)
    if args.cmd == "review" and args.action in ("approve", "reject") and args.id is None:
        p.error(f"review {args.action} requires a proposal id")
    if args.cmd == "review" and args.action == "reject" and not args.note:
        p.error("review reject requires -m - the proposer reads the reason")
    try:
        args.fn(args)
        # AFTER the command, not before: the command itself is the proof the
        # server is reachable, and flushing first would make every offline
        # command pay a failed round trip. `attention` is excluded because it
        # runs on every shell prompt and must stay silent and instant.
        if args.cmd != "attention":
            sent = flush_outbox()
            if sent:
                print(f"filed {sent} capture{'' if sent == 1 else 's'} saved earlier")
    except ConfigError as exc:
        sys.exit(f"error: {exc}")


if __name__ == "__main__":
    main()
