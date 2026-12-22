"""On/off settings read the usual spellings, not `1` alone. Each case needs a
fresh process: config reads the environment once, at import."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

FLAGS = {
    "SKEIN_REVIEW_SEPARATION": ("REVIEW_SEPARATION", False),
    "SKEIN_TURN_GUARD": ("TURN_GUARD", False),
    "SKEIN_EMBEDDINGS": ("EMBEDDINGS_ENABLED", False),
    "SKEIN_CONTEXT_PROACTIVE": ("CONTEXT_PROACTIVE", False),
    "SKEIN_SCHEDULER": ("SCHEDULER_ENABLED", True),
}


def _read(value: str) -> tuple[list[bool], str]:
    names = ", ".join(f"config.{attr}" for attr, _ in FLAGS.values())
    out = subprocess.run(  # noqa: S603 - this interpreter, names from FLAGS
        [
            sys.executable,
            "-c",
            f"import json; from app import config; print(json.dumps([{names}]))",
        ],
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, **dict.fromkeys(FLAGS, value)},
        check=True,
    )
    return json.loads(out.stdout), out.stderr


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", " 1 "])
def test_a_flag_turns_on(value):
    assert _read(value)[0] == [True] * len(FLAGS)


@pytest.mark.parametrize("value", ["0", "false", "no", "Off"])
def test_a_flag_turns_off(value):
    assert _read(value)[0] == [False] * len(FLAGS)


@pytest.mark.parametrize("value", ["", "ture"])
def test_a_blank_or_unknown_value_is_the_default(value):
    """Blank is how the suite and a compose file unset a variable. An unknown
    word must say so, or a typo turns separated duties off in silence."""
    flags, stderr = _read(value)
    assert flags == [default for _, default in FLAGS.values()]
    assert all((name in stderr) == bool(value) for name in FLAGS)
    assert "ture" not in stderr
