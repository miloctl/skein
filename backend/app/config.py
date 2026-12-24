"""Central configuration, loaded from environment / .env."""

import json
import logging
import math
import os
import sysconfig
from datetime import UTC, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from dotenv import load_dotenv
from yaml.events import AliasEvent
from yaml.nodes import MappingNode

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
_stock_candidates = (
    BASE_DIR / "skein_stock",
    Path(sysconfig.get_path("data")) / "skein_stock",
    BASE_DIR,
)
STOCK_DIR = next((path for path in _stock_candidates if (path / "fieldguide").is_dir()), BASE_DIR)
DATA_DIR = Path(os.getenv("SKEIN_DATA_DIR", BASE_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

# Deployment overlays: extra playbooks, personas and flocks, loaded with the
# stock directories. A file with the same slug replaces the stock file. Empty:
# no overlay.
_playbooks_overlay = os.getenv("SKEIN_PLAYBOOKS_DIR", "")
PLAYBOOKS_OVERLAY: Path | None = Path(_playbooks_overlay) if _playbooks_overlay else None
_personas_overlay = os.getenv("SKEIN_PERSONAS_DIR", "")
PERSONAS_OVERLAY: Path | None = Path(_personas_overlay) if _personas_overlay else None
_flocks_overlay = os.getenv("SKEIN_FLOCKS_DIR", "")
FLOCKS_OVERLAY: Path | None = Path(_flocks_overlay) if _flocks_overlay else None


def overlay_errors() -> list[str]:
    """A configured overlay dir that does not exist is ignored by the loaders
    (the deployment keeps working on stock content) - but silently, which is
    how an unmounted volume masquerades as a working overlay. /api/health
    carries this, on the MODEL_PROVIDER_ERROR precedent: degrade AND say so.
    Computed live so mounting the directory clears the error without a
    restart. Names the variable, never its value: /api/health reaches every
    signed-in user, and a filesystem path is deployment shape."""
    out = []
    for label, overlay in (
        ("SKEIN_PLAYBOOKS_DIR", PLAYBOOKS_OVERLAY),
        ("SKEIN_PERSONAS_DIR", PERSONAS_OVERLAY),
        ("SKEIN_FLOCKS_DIR", FLOCKS_OVERLAY),
    ):
        if overlay and not overlay.is_dir():
            out.append(
                f"{label} does not name a directory. Mount the directory or clear the variable."
            )
    return out


# A structured setting also takes a <NAME>_FILE path to a YAML file.
# deploy/k8s/README.md says which ones go in a Secret.


class _StructuredFault(ValueError):
    pass


class _StructuredLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        # json.dumps expands each alias, so a small document can take hundreds
        # of megabytes before its shape is checked.
        if self.check_event(AliasEvent):
            raise _StructuredFault("uses an alias. Remove YAML aliases")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        if not isinstance(node, MappingNode):
            raise _StructuredFault("has a mapping that is not valid YAML")
        self.flatten_mapping(node)
        out = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise _StructuredFault("has a mapping key that is not a string. Use string keys")
            if key in out:
                raise _StructuredFault("has a duplicate mapping key. Remove duplicate keys")
            out[key] = self.construct_object(value_node, deep=deep)
        return out


def _json_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise _StructuredFault("has a duplicate object key. Remove duplicate keys")
        out[key] = value
    return out


def _json_constant(_value):
    raise _StructuredFault("has a number that is not finite. Use a finite number")


def _validate_json_value(value) -> None:
    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if depth > 100:
            raise _StructuredFault("is nested too deeply. Reduce the nesting")
        if isinstance(item, dict):
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
        elif isinstance(item, float) and not math.isfinite(item):
            raise _StructuredFault("has a number that is not finite. Use a finite number")


def _strict_json(text: str):
    loaded = json.loads(text, object_pairs_hook=_json_object, parse_constant=_json_constant)
    _validate_json_value(loaded)
    return loaded


def _structured(name: str) -> tuple[str, str, str]:
    """JSON text, a fault, and `inline|file|both|unset` for one structured
    setting. Reads `<name>_FILE` when that is set, and `name` otherwise.

    A fault never carries the exception text. A YAML error quotes the line it
    failed on and an OSError carries the path, and every one of these strings
    reaches every signed-in user through /api/health and /api/agents/status -
    a params document is a plausible place an operator put a credential.
    """
    inline = os.getenv(name, "").strip()
    path = os.getenv(f"{name}_FILE", "").strip()
    if inline and path:
        # A winner would be served in silence while the operator edits the
        # other one.
        return "", f"{name} and {name}_FILE are both set. Set one of them.", "both"
    if not path:
        if not inline:
            return "", "", "unset"
        try:
            loaded = _strict_json(inline)
            return json.dumps(loaded, allow_nan=False), "", "inline"
        except _StructuredFault as exc:
            return "", f"{name} {exc}.", "inline"
        except RecursionError:
            return "", f"{name} is nested too deeply. Reduce the nesting.", "inline"
        except ValueError:
            return "", f"{name} is not valid JSON. Correct the document.", "inline"
    try:
        text = Path(path).read_text(encoding="utf-8")
        loaded = yaml.load(text, Loader=_StructuredLoader)  # noqa: S506 -- SafeLoader subclass
    except OSError as exc:
        # not str(exc), which holds the path
        return "", f"{name}_FILE cannot be read: {exc.strerror}.", "file"
    except UnicodeDecodeError:
        return "", f"{name}_FILE is not UTF-8 text.", "file"
    except _StructuredFault as exc:
        return "", f"{name}_FILE {exc}.", "file"
    except RecursionError:
        return "", f"{name}_FILE is nested too deeply. Reduce the nesting.", "file"
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark is not None else ""
        return "", f"{name}_FILE is not valid YAML{where}. Correct the document.", "file"
    except ValueError:
        # PyYAML raises a plain ValueError for a malformed date
        return "", f"{name}_FILE is not valid YAML. Correct the document.", "file"
    try:
        # An empty file loads as None, and each caller below refuses that by
        # its shape.
        _validate_json_value(loaded)
        return json.dumps(loaded, allow_nan=False), "", "file"
    except _StructuredFault as exc:
        return "", f"{name}_FILE {exc}.", "file"
    except RecursionError:
        return "", f"{name}_FILE is nested too deeply. Reduce the nesting.", "file"
    except ValueError:
        return "", f"{name}_FILE has a number that is not finite. Use a finite number.", "file"
    except TypeError:
        # YAML has types that JSON does not have, such as dates
        return "", f"{name}_FILE holds a value that is not JSON, such as a date.", "file"


def _flag(name: str, default: bool) -> bool:
    """An on/off setting. An unknown word keeps the default and says so: read
    as off, a typo turns separated duties off in silence. SKEIN_AGENT_REVIEW
    does not use this, because only `0` may open that gate."""
    value = os.getenv(name, "").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    if value:
        logging.getLogger("skein.config").warning(
            "%s has an unknown value. Set it to 1 or 0. Skein uses %d.", name, default
        )
    return default


# No default: one that connects serves an empty database, and a blank roster
# reads as data loss. db.init_db raises DATABASE_ERROR at startup.
def _database_url() -> str:
    url = os.getenv("SKEIN_DATABASE_URL", "").strip()
    if url:
        return url
    # Composed here, not as a URI in a manifest: a generated password with @ :
    # / % ? or # is read as a part of the URL. make_conninfo quotes each value.
    parts = {
        "host": os.getenv("SKEIN_DB_HOST", "").strip(),
        "port": os.getenv("SKEIN_DB_PORT", "").strip(),
        "user": os.getenv("SKEIN_DB_USER", "").strip(),
        "password": os.getenv("SKEIN_DB_PASSWORD", ""),
        "dbname": os.getenv("SKEIN_DB_NAME", "").strip(),
    }
    if not all(parts[key] for key in ("host", "user", "password", "dbname")):
        return ""
    from psycopg.conninfo import make_conninfo

    return make_conninfo(**{key: value for key, value in parts.items() if value})


DATABASE_URL = _database_url()
DATABASE_ERROR = (
    ""
    if DATABASE_URL
    else "SKEIN_DATABASE_URL is not set. Set it, or set SKEIN_DB_HOST,"
    " SKEIN_DB_NAME, SKEIN_DB_USER, and SKEIN_DB_PASSWORD."
)
# The author-private records (1:1 notes, the feedback journal). No privilege
# protects them: one role reads every schema, so only services/private_notes.py
# can name a `private.` table. The database backup holds this schema, and the
# platform mirror does not.
PRIVATE_SCHEMA = "private"
# Session files from before sessions were rows, for the one-time import
# (agents/session_store.py).
SESSIONS_DIR = DATA_DIR / "sessions"
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

# Every model provider. Only agents/team_agent.py::_model can branch on a name.
#   default_model    for an unset SKEIN_MODEL_ID. None: the operator must set it.
#   attachments      what an attached file can become. Empty where the operator
#                    chooses the served model: a wrong yes is a 400 that ends the
#                    turn. A SKEIN_MODELS entry turns it on (attachment_support).
#   base_url         "forbidden": a leftover SKEIN_MODEL_BASE_URL sends a paid
#                    provider's traffic and key to another host.
#   key_env          the provider's own key variable. Empty: no ambient key is
#                    read, because it needs none or because it is a leak.
#   key_required     a missing key is a fault. False where a server can run
#                    without one, or a working local ollama is refused.
#   typed_output_cap MAX_TOKENS reaches it. The openai family takes the cap in
#                    params, under the served model's own key.
#   output_cap_params       the params keys that can replace that cap
#   params_as_model_config  params become constructor arguments, so an entry's
#                    typed fields can replace them
PROVIDERS: dict[str, dict] = {
    "mock": {
        "default_model": "mock",
        "attachments": (),
        "base_url": "forbidden",
        "key_env": "",
        "key_required": False,
        "typed_output_cap": False,
        "output_cap_params": (),
        "params_as_model_config": False,
    },
    "anthropic": {
        "default_model": "claude-opus-4-8",
        "attachments": ("image", "document"),
        "base_url": "forbidden",
        "key_env": "ANTHROPIC_API_KEY",
        "key_required": True,
        "typed_output_cap": True,
        "output_cap_params": ("max_tokens",),
        "params_as_model_config": False,
    },
    "openai": {
        "default_model": "gpt-5",
        "attachments": ("image", "document"),
        "base_url": "forbidden",
        "key_env": "OPENAI_API_KEY",
        "key_required": True,
        "typed_output_cap": False,
        "output_cap_params": ("max_tokens", "max_completion_tokens"),
        "params_as_model_config": False,
    },
    # Any server with the OpenAI wire format: vLLM, LM Studio, OpenRouter,
    # Azure OpenAI, LiteLLM. key_env is empty on purpose: OPENAI_API_KEY would
    # send a paid key to the host that the operator named. That host's key goes
    # in SKEIN_MODEL_API_KEY.
    "openai_compatible": {
        "default_model": None,
        "attachments": (),
        "base_url": "required",
        "key_env": "",
        "key_required": False,
        "typed_output_cap": False,
        "output_cap_params": ("max_tokens", "max_completion_tokens"),
        "params_as_model_config": False,
    },
    # OLLAMA_API_KEY is for Ollama's hosted models. A local ollama takes no
    # key.
    "ollama": {
        "default_model": "gpt-oss:120b-cloud",
        # empty, though the SDK can send an image: the served model can refuse
        # it
        "attachments": (),
        "base_url": "forbidden",
        "key_env": "OLLAMA_API_KEY",
        "key_required": False,
        "typed_output_cap": True,
        "output_cap_params": ("max_tokens",),
        "params_as_model_config": True,
    },
    # The credentials come from the AWS chain (instance role, AWS_PROFILE). No
    # default model: a Claude model needs an inference profile for the region
    # (us., eu., apac.), and a bare id is refused.
    "bedrock": {
        "default_model": None,
        "attachments": ("image", "document"),
        "base_url": "forbidden",
        "key_env": "",
        "key_required": False,
        "typed_output_cap": True,
        "output_cap_params": ("max_tokens",),
        "params_as_model_config": True,
    },
}

_raw_model_provider = os.getenv("SKEIN_MODEL_PROVIDER")
MODEL_PROVIDER_SOURCE = "env" if _raw_model_provider is not None else "default"
MODEL_PROVIDER = (_raw_model_provider if _raw_model_provider is not None else "mock").lower()
MODEL_BASE_URL = os.getenv("SKEIN_MODEL_BASE_URL", "")
MODEL_API_KEY = os.getenv("SKEIN_MODEL_API_KEY", "")

# Free-form provider settings, such as temperature. The lowest layer: an entry,
# a persona and a reasoning level each replace a key
# (agents/team_agent.py::_model).
MODEL_PARAMS: dict = {}
MODEL_PARAMS_SOURCE = "unset"
# These select where the request goes, replace fields that the app owns, or
# replace the client that holds the key. With one of them, the menu and the
# accounting name one route while another request runs.
MODEL_ROUTING_PARAM_KEYS = frozenset({"model", "model_id", "modelId"})
MODEL_CLIENT_CONTROL_PARAM_KEYS = frozenset(
    {
        "endpoint_url",
        "region_name",
        "boto_session",
        "boto_client_config",
        "host",
        "ollama_client_args",
    }
)
MODEL_REQUEST_CONTROL_PARAM_KEYS = frozenset(
    {"messages", "tools", "system", "tool_choice", "stream", "stream_options", "timeout"}
)
MODEL_FORBIDDEN_PARAM_KEYS = (
    MODEL_ROUTING_PARAM_KEYS | MODEL_CLIENT_CONTROL_PARAM_KEYS | MODEL_REQUEST_CONTROL_PARAM_KEYS
)
_MODEL_ESCAPE_FORBIDDEN = {
    # OpenRouter's three routing controls: a fallback list sends the request to
    # a model that the menu and the accounting never name
    "extra_body": MODEL_ROUTING_PARAM_KEYS
    | MODEL_REQUEST_CONTROL_PARAM_KEYS
    | {"provider", "models", "route", "max_tokens", "max_completion_tokens"},
    "extra_query": MODEL_ROUTING_PARAM_KEYS | {"provider"},
    "additional_args": MODEL_ROUTING_PARAM_KEYS
    | MODEL_REQUEST_CONTROL_PARAM_KEYS
    | {
        "toolConfig",
        "options",
        "inferenceConfig",
        "additionalModelRequestFields",
        "max_tokens",
        "max_completion_tokens",
    },
}


def _sanitize_model_escape(
    value, path: str, immediate: frozenset[str] | set[str], faults: list[str]
):
    if isinstance(value, dict):
        out = {}
        for key, child in value.items():
            child_path = f"{path}.{key}"
            if key in MODEL_ROUTING_PARAM_KEYS or key in immediate:
                faults.append(child_path)
            else:
                out[key] = _sanitize_model_escape(child, child_path, frozenset(), faults)
        return out
    if isinstance(value, list):
        return [_sanitize_model_escape(child, f"{path}[]", frozenset(), faults) for child in value]
    return value


def sanitize_model_params(params: dict) -> tuple[dict, tuple[str, ...]]:
    """A defensive copy without routing, client, or app-owned request fields."""
    out: dict = {}
    faults: list[str] = []
    for key, value in params.items():
        if key in MODEL_FORBIDDEN_PARAM_KEYS:
            faults.append(key)
        elif key in _MODEL_ESCAPE_FORBIDDEN:
            if value is None:
                out[key] = None
            elif not isinstance(value, dict):
                faults.append(key)
            else:
                out[key] = _sanitize_model_escape(value, key, _MODEL_ESCAPE_FORBIDDEN[key], faults)
        else:
            out[key] = value
    return out, tuple(sorted(set(faults)))


# Nothing here can raise at import: every route, the calendar feed and the
# backups import this module. A bad model setting is recorded, and the agent
# build raises it (agents/team_agent.py), so the chat shows it while the REST
# API runs.
MODEL_PROVIDER_ERROR = ""

_raw_max_tokens = os.getenv("SKEIN_MAX_TOKENS", "").strip()
MAX_TOKENS_SOURCE = "env" if _raw_max_tokens else "default"
try:
    MAX_TOKENS = int(_raw_max_tokens or 4096)
except ValueError:
    MAX_TOKENS = 4096
    MAX_TOKENS_SOURCE = "fallback"
    MODEL_PROVIDER_ERROR = (
        "SKEIN_MAX_TOKENS is not a whole number. Correct it, or remove the variable."
        " Until then, no model runs."
    )

if MODEL_PROVIDER not in PROVIDERS:
    MODEL_PROVIDER_ERROR = (
        f"unknown SKEIN_MODEL_PROVIDER {MODEL_PROVIDER!r} -"
        f" expected one of: {', '.join(sorted(PROVIDERS))}"
    )
elif PROVIDERS[MODEL_PROVIDER]["base_url"] == "required" and not MODEL_BASE_URL:
    MODEL_PROVIDER_ERROR = f"SKEIN_MODEL_PROVIDER={MODEL_PROVIDER} requires SKEIN_MODEL_BASE_URL"
elif PROVIDERS[MODEL_PROVIDER]["base_url"] == "forbidden" and MODEL_BASE_URL:
    # a leftover URL sends a paid provider's traffic and key to another host
    MODEL_PROVIDER_ERROR = (
        f"SKEIN_MODEL_PROVIDER={MODEL_PROVIDER} does not accept SKEIN_MODEL_BASE_URL -"
        " use openai_compatible to point at a custom endpoint"
    )

# After the checks above: a recorded fault must not be replaced, and an unknown
# provider has no entry. Without this, /api/health shows no fault and each chat
# turn fails with the provider's own 401.
if (
    not MODEL_PROVIDER_ERROR
    and PROVIDERS[MODEL_PROVIDER]["key_required"]
    and not (MODEL_API_KEY or os.getenv(PROVIDERS[MODEL_PROVIDER]["key_env"]))
):
    MODEL_PROVIDER_ERROR = (
        f"SKEIN_MODEL_PROVIDER={MODEL_PROVIDER} needs a key -"
        f" set {PROVIDERS[MODEL_PROVIDER]['key_env']} or SKEIN_MODEL_API_KEY"
    )

if not MODEL_PROVIDER_ERROR:
    _raw, MODEL_PROVIDER_ERROR, MODEL_PARAMS_SOURCE = _structured("SKEIN_MODEL_PARAMS")
    if _raw:
        try:
            parsed_params = json.loads(_raw)
            if not isinstance(parsed_params, dict):
                raise TypeError("not a JSON object")
            MODEL_PARAMS, forbidden = sanitize_model_params(parsed_params)
            if forbidden:
                MODEL_PARAMS = {}
                MODEL_PROVIDER_ERROR = (
                    f"SKEIN_MODEL_PARAMS has forbidden fields: {', '.join(forbidden)}."
                    " Configure model routing and provider clients outside params."
                )
        except (json.JSONDecodeError, TypeError) as exc:
            MODEL_PARAMS = {}
            MODEL_PROVIDER_ERROR = f"SKEIN_MODEL_PARAMS is not a JSON object: {exc}"


def _finite_price(v) -> bool:
    """A usable price component: a real non-negative number. bool is an int
    in Python, json.loads parses the bare Infinity token, and math.isfinite
    converts to a C double first - so a 309-digit JSON integer raises
    OverflowError, and an uncaught raise here takes down every importer of
    config (the _ctx_num rule, and the exact trap its docstring records)."""
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    try:
        return math.isfinite(v) and v >= 0
    except OverflowError:
        return False


# USD per million tokens: {"model-id": [input, output]}. Empty by default: a
# shipped price goes out of date and reads as accounting. A model with no price
# costs NULL, not 0. A bad value never stops the provider.
MODEL_PRICES: dict[str, tuple[float, float]] = {}
_raw_prices, MODEL_PRICES_ERROR, MODEL_PRICES_SOURCE = _structured("SKEIN_MODEL_PRICES")
if _raw_prices:
    try:
        _parsed = json.loads(_raw_prices)
        if not isinstance(_parsed, dict):
            raise TypeError("not a JSON object")
        for _mid, _pair in _parsed.items():
            if (
                not isinstance(_pair, (list, tuple))
                or len(_pair) != 2
                or not all(_finite_price(x) for x in _pair)
            ):
                raise TypeError(f"{_mid!r} must map to [input_usd_per_mtok, output_usd_per_mtok]")
            MODEL_PRICES[str(_mid)] = (float(_pair[0]), float(_pair[1]))
    except (json.JSONDecodeError, TypeError) as exc:
        MODEL_PRICES = {}
        MODEL_PRICES_ERROR = f"SKEIN_MODEL_PRICES is unusable: {exc}. No costs are estimated."
# Copied before the budget check adds its own fault: the model summary must not
# blame a good price file for a bad budget.
MODEL_PRICE_TABLE_ERROR = MODEL_PRICES_ERROR

# the monthly limit for the budget finding. 0: off.
try:
    MONTHLY_BUDGET_USD = float(os.getenv("SKEIN_MONTHLY_BUDGET_USD", "").strip() or 0)
    if not math.isfinite(MONTHLY_BUDGET_USD) or MONTHLY_BUDGET_USD < 0:
        raise ValueError
except (ValueError, OverflowError):
    MONTHLY_BUDGET_USD = 0.0
    MODEL_PRICES_ERROR = (MODEL_PRICES_ERROR + " " if MODEL_PRICES_ERROR else "") + (
        "SKEIN_MONTHLY_BUDGET_USD is not a usable number. The budget rule is off."
    )

# The models that an administrator can pick in Settings. The operator writes
# the menu, so it is env-only: app_settings is in every backup, and params can
# hold a credential.
#
# One bad entry voids the whole menu, because a partial one looks complete. All
# faults are reported together, so two typos need one restart. A fault names
# positions, ids and fields, never a value: every signed-in user reads it.
#
# schemas/skein_models.schema.json is the same contract
# (tests/test_model_registry.py).
_MODEL_ENTRY_FIELDS = frozenset(
    {
        "id",
        "label",
        "detail",
        "max_tokens",
        "context_tokens",
        "price",
        "params",
        "attachments",
        "reasoning",
    }
)
# what an attached file can become for this model (attachment_support)
_MODEL_ATTACHMENT_KINDS = ("image", "document")
# Only what usage.py::cost_for multiplies. No cached_input: usage_log has no
# cache-read tokens, and a price that nothing uses reads as one in effect.
_MODEL_PRICE_FIELDS = frozenset({"input", "output"})
# In display order: OpenAI's reasoning_effort values and Anthropic's `max`. An
# entry gives the params of each level, because the right request differs per
# model. No name can be a YAML 1.1 boolean: an unquoted `off` loads as False,
# and _StructuredLoader then refuses the whole menu.
REASONING_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
# A level merges into these one level deep. Replaced whole, a level that adds
# extra_body.reasoning drops the entry's other fields there. Not `thinking`: an
# adaptive level then inherits a budget_tokens that newer Claude models refuse.
_LEVEL_MERGED_PARAMS = frozenset(
    {"extra_body", "extra_query", "additional_args", "additional_request_fields", "options"}
)


def merge_level(base: dict, level: dict) -> dict:
    """`base` with a reasoning level's params on top (_LEVEL_MERGED_PARAMS
    one level deep). A null removes the key it names, at either depth: thinking
    models refuse the temperature a persona or SKEIN_MODEL_PARAMS sends."""
    out = dict(base)
    for key, value in level.items():
        if value is None:
            out.pop(key, None)
        elif key in _LEVEL_MERGED_PARAMS and isinstance(value, dict):
            inner = dict(out[key]) if isinstance(out.get(key), dict) else {}
            for field, setting in value.items():
                if setting is None:
                    inner.pop(field, None)
                else:
                    inner[field] = setting
            out[key] = inner
        else:
            out[key] = value
    return out


def _as_whole(v) -> int | None:
    """The value as an int, or None when it is not a whole number. Accepts a
    zero-fraction float on purpose - see the call sites. inf/nan fail
    is_integer(), and a float too large for int never parses from JSON as a
    float without becoming inf first, so no overflow path exists here."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return None


def _budgets(value) -> list:
    """Every budget_tokens value at any depth: Anthropic puts it under
    thinking, Bedrock one level deeper under additional_request_fields."""
    if isinstance(value, dict):
        return [
            found
            for key, child in value.items()
            for found in ([child] if key == "budget_tokens" else _budgets(child))
        ]
    if isinstance(value, list):
        return [found for child in value for found in _budgets(child)]
    return []


def _reasoning_faults(tag: str, raw, entry_cap: int | None, params: dict) -> tuple[dict, list]:
    """The entry's reasoning levels in vocabulary order, and their faults."""
    if not isinstance(raw, dict) or not raw:
        return {}, [f"{tag}: reasoning must be a JSON object with 1 or more levels."]
    faults = []
    if unknown := sorted(set(raw) - set(REASONING_LEVELS)):
        faults.append(
            f"{tag}: reasoning has unknown levels: {', '.join(unknown)}."
            f" Use {', '.join(REASONING_LEVELS)}."
        )
    levels = {}
    for name in (n for n in REASONING_LEVELS if n in raw):
        level = raw[name]
        if not isinstance(level, dict):
            faults.append(f"{tag}: reasoning.{name} must be a JSON object.")
            continue
        safe, forbidden = sanitize_model_params(level)
        if forbidden:
            faults.append(
                f"{tag}: reasoning.{name} contains forbidden fields: {', '.join(forbidden)}."
                " Configure model routing and provider clients outside params."
            )
            continue
        # null removes the cap (merge_level), and the provider's own default is
        # not known to the check below
        if "max_tokens" in level and (_as_whole(level["max_tokens"]) or 0) < 1:
            faults.append(
                f"{tag}: reasoning.{name}.max_tokens must be a whole number of 1 or more."
            )
            continue
        # Anthropic refuses budget_tokens >= max_tokens, so an unchecked level
        # fails on every turn. This checks the request that team_agent._model
        # builds. The openai family sends a cap only when params hold one, and
        # without one there is no limit to check.
        caps = PROVIDERS[EFFECTIVE_PROVIDER]
        typed = caps["typed_output_cap"]
        request = merge_level(
            {
                **MODEL_PARAMS,
                **({"max_tokens": entry_cap} if typed and entry_cap else {}),
                **params,
            },
            safe,
        )
        sent = [_as_whole(request[k]) for k in caps["output_cap_params"] if k in request]
        limit = next((cap for cap in sent if cap), MAX_TOKENS if typed else None)
        budgets = [_as_whole(b) for b in _budgets(request)]
        if limit is not None and any(b is None or b >= limit for b in budgets):
            faults.append(
                f"{tag}: reasoning.{name}: budget_tokens must be a whole number below the"
                " output cap that the request sends. Set a smaller budget, or raise the output"
                " cap in the level."
            )
            continue
        levels[name] = safe
    return levels, faults


def _model_entry_faults(tag: str, mid: str | None, entry: dict, out: dict[str, dict]) -> list[str]:
    """Faults for one entry, appended to nothing - the caller collects. On a
    clean entry with a usable id the normalized form lands in `out` keyed by
    id. `mid` is None when the caller already faulted the id - field checks
    still run so one restart reports everything, but nothing is stored."""
    faults = []
    if unknown := sorted(set(entry) - _MODEL_ENTRY_FIELDS):
        faults.append(f"{tag} has unknown fields: {', '.join(unknown)}. Remove them.")
    label = entry.get("label")
    if label is not None and not (isinstance(label, str) and 0 < len(label) <= 80):
        faults.append(f"{tag}: label must be a string of 1 to 80 characters.")
    detail = entry.get("detail")
    if detail is not None and not (isinstance(detail, str) and 0 < len(detail) <= 200):
        faults.append(f"{tag}: detail must be a string of 1 to 200 characters.")
    # _as_whole: JSON Schema's "integer" permits 4096.0, so the code must too.
    # It refuses a bool, or `true` becomes a cap of 1 token.
    max_tokens = entry.get("max_tokens")
    if max_tokens is not None:
        max_tokens = _as_whole(max_tokens)
        if max_tokens is None or max_tokens < 1:
            max_tokens = None
            faults.append(f"{tag}: max_tokens must be a whole number of 1 or more.")
    context_tokens = entry.get("context_tokens")
    if context_tokens is not None:
        context_tokens = _as_whole(context_tokens)
        if context_tokens is None or context_tokens < 1024:
            context_tokens = None
            faults.append(f"{tag}: context_tokens must be a whole number of 1024 or more.")
    price = entry.get("price")
    pair: tuple[float, float] | None = None
    if price is not None:
        if not isinstance(price, dict):
            faults.append(f"{tag}: price must be a JSON object with input and output.")
        else:
            if unknown := sorted(set(price) - _MODEL_PRICE_FIELDS):
                faults.append(
                    f"{tag}: price has unknown fields: {', '.join(unknown)}. Remove them."
                )
            for k in ("input", "output"):
                if not _finite_price(price.get(k)):
                    faults.append(f"{tag}: price.{k} must be a number of 0 or more.")
            if not faults:
                pair = (float(price["input"]), float(price["output"]))
    params = entry.get("params")
    safe_params: dict = {}
    if params is not None and not isinstance(params, dict):
        faults.append(f"{tag}: params must be a JSON object.")
    elif params is not None:
        safe_params, forbidden = sanitize_model_params(params)
        if forbidden:
            faults.append(
                f"{tag}: params contains forbidden fields: {', '.join(forbidden)}."
                " Configure model routing and provider clients outside params."
            )
    # None and () differ: an absent field takes the provider's value, and an
    # empty list turns attachments off for this model.
    attachments: tuple[str, ...] | None = None
    raw_attachments = entry.get("attachments")
    if raw_attachments is not None:
        if not isinstance(raw_attachments, list) or not all(
            isinstance(k, str) for k in raw_attachments
        ):
            faults.append(f"{tag}: attachments must be a JSON array of strings.")
        elif unknown := sorted(set(raw_attachments) - set(_MODEL_ATTACHMENT_KINDS)):
            faults.append(
                f"{tag}: attachments has unknown kinds: {', '.join(unknown)}."
                f" Use {' or '.join(_MODEL_ATTACHMENT_KINDS)}."
            )
        else:
            attachments = tuple(dict.fromkeys(raw_attachments))
    reasoning: dict = {}
    if "reasoning" in entry:
        reasoning, level_faults = _reasoning_faults(
            tag, entry["reasoning"], max_tokens, safe_params
        )
        faults.extend(level_faults)
    if not faults and mid:
        out[mid] = {
            "id": mid,
            "label": (label or mid),
            "detail": detail or "",
            "max_tokens": max_tokens,
            "context_tokens": context_tokens,
            "price": pair,
            "params": safe_params,
            "attachments": attachments,
            "reasoning": reasoning,
        }
    return faults


# The provider in force. After a fault above it is mock, and the agent build
# raises the fault. Set before the menu below, whose budget check reads it.
EFFECTIVE_PROVIDER = "mock" if MODEL_PROVIDER_ERROR else MODEL_PROVIDER
_default_model = PROVIDERS[EFFECTIVE_PROVIDER]["default_model"]
_raw_model_id = os.getenv("SKEIN_MODEL_ID", "")
MODEL_ID_SOURCE = "env" if _raw_model_id else "provider_default"
MODEL_ID = _raw_model_id or _default_model or ""
if EFFECTIVE_PROVIDER != "mock" and not MODEL_ID:
    MODEL_PROVIDER_ERROR = (
        f"SKEIN_MODEL_PROVIDER={MODEL_PROVIDER} has no default model -"
        " set SKEIN_MODEL_ID to whatever the endpoint serves"
    )
    EFFECTIVE_PROVIDER, MODEL_ID = "mock", "mock"
    MODEL_ID_SOURCE = "fallback"


MODELS: dict[str, dict] = {}
_raw_models, MODELS_ERROR, MODELS_SOURCE = _structured("SKEIN_MODELS")
if _raw_models:
    _model_faults: list[str] = []
    _parsed_models: list | None = None
    try:
        _decoded = json.loads(_raw_models)
        if not isinstance(_decoded, list):
            _model_faults.append("the value is not a JSON array.")
        elif not _decoded:
            _model_faults.append("the array is empty. Remove the variable or add an entry.")
        else:
            _parsed_models = _decoded
    except json.JSONDecodeError as exc:
        # the text of exc holds a position only, never the document
        _model_faults.append(f"the value is not JSON ({exc}).")
    if _parsed_models is not None:
        for _i, _entry in enumerate(_parsed_models):
            if not isinstance(_entry, dict):
                _model_faults.append(f"entry {_i + 1} is not a JSON object.")
                continue
            _raw_entry_id = _entry.get("id")
            _entry_id: str | None = None
            if not (isinstance(_raw_entry_id, str) and _raw_entry_id.strip()):
                _tag = f"entry {_i + 1}"
                _model_faults.append(f"{_tag} has no usable id.")
            else:
                _entry_id = _raw_entry_id.strip()
                _tag = f"entry {_i + 1} ({_entry_id})"
                if _entry_id in MODELS:
                    _model_faults.append(f"{_tag} repeats an earlier id.")
            _model_faults.extend(_model_entry_faults(_tag, _entry_id, _entry, MODELS))
    if _model_faults:
        MODELS = {}
        MODELS_ERROR = (
            "SKEIN_MODELS is unusable: " + " ".join(_model_faults) + " The model menu is off."
        )


# The document formats that a provider accepts, where it takes fewer than
# uploads.DOCUMENTS. Absent: all of them. A docx sent to anthropic ends the
# turn. A text format needs no entry, because it is sent as prose.
_PROVIDER_DOCUMENT_FORMATS: dict[str, frozenset[str]] = {
    "anthropic": frozenset({"pdf", "txt"}),
    "openai": frozenset({"pdf"}),
    "openai_compatible": frozenset({"pdf"}),
}


def document_formats() -> frozenset[str] | None:
    """The document formats this provider accepts, or None for no restriction.

    None rather than "every format": the full list lives in
    services/uploads.py::DOCUMENTS, and config may not import a service - the
    dependency runs the other way. The caller already knows the format it
    holds, so it only needs to be told when the provider is narrower.
    """
    return _PROVIDER_DOCUMENT_FORMATS.get(EFFECTIVE_PROVIDER)


def attachment_support(model_id: str = "") -> tuple[str, ...]:
    """What a chat attachment may become for the model actually in use.

    The MODEL's declaration wins whole when it has one, because only the
    operator knows what the endpoint they chose is serving; otherwise the
    provider default applies. A declared empty list therefore turns
    attachments off for one model on an otherwise capable provider, and an
    absent entry on ollama or openai_compatible means "no", not "unknown" -
    guessing yes is a 400 that kills the turn, guessing no is a line telling
    the reader the model cannot open that file.

    Model ids reaching here come from SKEIN_MODEL_ID, the admin pick, or a
    persona override, and each is a plain id - a miss just falls through to
    the provider default, which is the same answer as before the entry
    existed.
    """
    entry = MODELS.get(model_id or MODEL_ID)
    if entry and entry["attachments"] is not None:
        return entry["attachments"]
    return tuple(PROVIDERS.get(EFFECTIVE_PROVIDER, {}).get("attachments", ()))


# A second model on the same provider, which describes an image that the chat
# model cannot read. Empty: off.
#
# A model id only, never a provider or a URL: that would send a person's
# private file to a host that nobody configured. It runs before the turn's
# first token, so a slow one is a slow answer.
VISION_MODEL = os.getenv("SKEIN_VISION_MODEL", "").strip()
# A second model on the same provider, for the conversation summary and the
# chat title. Empty: no second model.
AUX_MODEL = os.getenv("SKEIN_AUX_MODEL", "").strip()


def menu_warnings() -> list[str]:
    """The env default running outside its own menu - the same drift class as
    a persona model the menu does not list (personas.unlisted_model_warnings),
    reported beside it on /api/health. Legal on purpose: the menu constrains the
    ADMIN pick, never the operator's env - so this warns, it does not fault.
    A function, not a constant, so the suite's config monkeypatching reads
    through."""
    if not MODELS or EFFECTIVE_PROVIDER == "mock":
        return []
    return [
        f"{name} is not in the SKEIN_MODELS menu."
        for name, value in (("SKEIN_MODEL_ID", MODEL_ID), ("SKEIN_AUX_MODEL", AUX_MODEL))
        if value and value not in MODELS
    ]


# The local daemon, which passes *-cloud models on after `ollama signin`. For
# Ollama Cloud without a daemon, set https://ollama.com and OLLAMA_API_KEY.
OLLAMA_HOST = os.getenv("SKEIN_OLLAMA_HOST", "") or "http://localhost:11434"

# Its own provider, not SKEIN_MODEL_PROVIDER: anthropic and bedrock have no
# embeddings, and the vectors are stored, so a change of chat model would make
# each one useless. A fault is recorded and never raised.
EMBED_PROVIDERS: dict[str, dict] = {
    # Forbidden on ollama too: its endpoint comes from SKEIN_OLLAMA_HOST, and a
    # leftover URL gets the Ollama Cloud key.
    "openai": {
        "default_model": "text-embedding-3-small",
        "base_url": "forbidden",
        "key_env": "OPENAI_API_KEY",
    },
    # never OPENAI_API_KEY, as for the chat provider
    "openai_compatible": {"default_model": None, "base_url": "required", "key_env": ""},
    "ollama": {"default_model": None, "base_url": "forbidden", "key_env": "OLLAMA_API_KEY"},
}

EMBEDDINGS_ENABLED = _flag("SKEIN_EMBEDDINGS", False)
EMBED_PROVIDER = os.getenv("SKEIN_EMBED_PROVIDER", "openai").lower()
EMBED_MODEL = os.getenv("SKEIN_EMBED_MODEL", "")
EMBED_API_KEY = os.getenv("SKEIN_EMBED_API_KEY", "")
_embed_base = os.getenv("SKEIN_EMBED_BASE_URL", "")

# The lowest similarity that is a match. Without it, a nonsense query fills a
# page. It differs per model: nomic-embed-text gives unrelated text about 0.5
# and a real match about 0.65. To set it, search for nonsense, read the top
# score, and use a higher one.
try:
    EMBED_MIN_SCORE = float(os.getenv("SKEIN_EMBED_MIN_SCORE", "").strip() or 0.5)
except ValueError:
    EMBED_MIN_SCORE = math.nan  # refused by the range check below

EMBEDDINGS_ERROR = ""
EMBED_BASE_URL = ""
if EMBEDDINGS_ENABLED:
    if EMBED_PROVIDER not in EMBED_PROVIDERS:
        EMBEDDINGS_ERROR = (
            f"unknown SKEIN_EMBED_PROVIDER {EMBED_PROVIDER!r} -"
            f" expected one of: {', '.join(sorted(EMBED_PROVIDERS))}"
        )
    else:
        EMBED_MODEL = EMBED_MODEL or EMBED_PROVIDERS[EMBED_PROVIDER]["default_model"] or ""
        _embed_rule = EMBED_PROVIDERS[EMBED_PROVIDER]["base_url"]
        if _embed_rule == "forbidden" and _embed_base:
            EMBEDDINGS_ERROR = (
                f"SKEIN_EMBED_PROVIDER={EMBED_PROVIDER} does not accept SKEIN_EMBED_BASE_URL -"
                " use openai_compatible to point at a custom endpoint"
                " (the ollama endpoint derives from SKEIN_OLLAMA_HOST)"
            )
        elif _embed_rule == "required" and not _embed_base:
            EMBEDDINGS_ERROR = (
                "SKEIN_EMBED_PROVIDER=openai_compatible requires SKEIN_EMBED_BASE_URL"
            )
        elif not EMBED_MODEL:
            EMBEDDINGS_ERROR = (
                f"SKEIN_EMBED_PROVIDER={EMBED_PROVIDER} has no default model -"
                " set SKEIN_EMBED_MODEL to what the endpoint serves"
            )
        elif EMBED_PROVIDER == "openai" and not (EMBED_API_KEY or os.getenv("OPENAI_API_KEY")):
            EMBEDDINGS_ERROR = (
                "SKEIN_EMBEDDINGS=1 with SKEIN_EMBED_PROVIDER=openai needs OPENAI_API_KEY"
                " (or SKEIN_EMBED_API_KEY) - semantic search is off. Keyless option:"
                " SKEIN_EMBED_PROVIDER=ollama with a pulled embedding model."
            )
        elif not -1 <= EMBED_MIN_SCORE <= 1:
            EMBEDDINGS_ERROR = (
                "SKEIN_EMBED_MIN_SCORE is not a number from -1 to 1. Correct it, or remove"
                " the variable. Until then, semantic search is off."
            )
        if not EMBEDDINGS_ERROR:
            if EMBED_PROVIDER == "ollama":
                EMBED_BASE_URL = OLLAMA_HOST.rstrip("/") + "/v1"
            else:
                EMBED_BASE_URL = _embed_base

EMBED_READY = EMBEDDINGS_ENABLED and not EMBEDDINGS_ERROR


def embed_key() -> str:
    """Credential for the embeddings endpoint. Same rules as provider_key():
    the explicit override wins, ambient keys only where the registry names
    one, and openai_compatible never inherits a paid OpenAI key."""
    if EMBED_API_KEY:
        return EMBED_API_KEY
    env = EMBED_PROVIDERS.get(EMBED_PROVIDER, {}).get("key_env", "")
    return os.getenv(env, "") if env else ""


def provider_key() -> str:
    """Credential for the configured provider.

    SKEIN_MODEL_API_KEY always wins; otherwise the provider's own env var, but
    ONLY where the registry names one. A provider with an empty key_env never
    picks up an ambient key - that is what keeps OPENAI_API_KEY from being
    posted to a third-party openai_compatible endpoint.
    """
    if MODEL_API_KEY:
        return MODEL_API_KEY
    env = PROVIDERS.get(EFFECTIVE_PROVIDER, {}).get("key_env", "")
    return os.getenv(env, "") if env else ""


# An agent's write waits for a person's review. Only `0` turns this off:
# compared with "1", a deployment that sets `true` writes with no review and no
# message. The authority matrix gives an agent more freedom per entity.
AGENT_REVIEW = os.getenv("SKEIN_AGENT_REVIEW", "").strip() != "0"

# With this on, the person a proposal came from cannot approve it, except where
# nobody else can read it (services/review.py::_check_separation). Off by
# default: in a small team, that person is often the only one who can judge it.
REVIEW_SEPARATION = _flag("SKEIN_REVIEW_SEPARATION", False)

# With this on, a chat turn that filed nothing for a capture prefix costs one
# more model call, which asks the agent to file it. The note that says so is
# free and always on.
TURN_GUARD = _flag("SKEIN_TURN_GUARD", False)

# How a long chat stays inside the model's context window: "sliding" drops the
# oldest messages, and "summarize" pays one model call to condense them. No
# CONTEXT setting applies to the mock provider, which has no conversation
# manager.
CONTEXT_STRATEGIES = ("sliding", "summarize")
_raw_context_strategy = os.getenv("SKEIN_CONTEXT_STRATEGY", "").strip()
CONTEXT_STRATEGY_SOURCE = "env" if _raw_context_strategy else "default"
CONTEXT_STRATEGY = _raw_context_strategy.lower() or "sliding"
_CONTEXT_FAULTS: list[str] = []

if CONTEXT_STRATEGY not in CONTEXT_STRATEGIES:
    _CONTEXT_FAULTS.append(
        # It does not name the strategy in use: the Settings choice replaces
        # this value, and "Using sliding" would be false.
        f"unknown SKEIN_CONTEXT_STRATEGY {CONTEXT_STRATEGY!r}."
        f" Expected one of: {', '.join(CONTEXT_STRATEGIES)}."
    )
    CONTEXT_STRATEGY = "sliding"
    CONTEXT_STRATEGY_SOURCE = "fallback"


def _ctx_num(name: str, default, cast, low=None, high=None):
    """A bad value degrades to the default and says so, rather than raising at
    import and taking the REST API down with it.

    Range-checked HERE rather than left to the SDK. Out of range, the managers
    either raise at construction (a negative window: every chat turn fails
    while /api/health stays green) or silently clamp (a ratio above 0.8: the
    operator believes a number that is not in effect). Both are the same bug -
    a setting that does not mean what it says - so both are refused up front.

    EVERY fault is collected, not just the first: these knobs are independent,
    so reporting one at a time makes an operator with two typos restart twice.
    """
    raw = os.getenv(name, "").strip()
    try:
        value = cast(raw or default)
        # nan passes every < and > check. isfinite() raises OverflowError for a
        # 309-digit integer.
        if not math.isfinite(value):
            _CONTEXT_FAULTS.append(
                f"{name} is not a real number. Skein ignores it. The default is {default}."
            )
            return default
    except (ValueError, OverflowError):
        _CONTEXT_FAULTS.append(
            f"{name} is not a usable number. Skein ignores it. The default is {default}."
        )
        return default
    if (low is not None and value < low) or (high is not None and value > high):
        bounds = f"{low} to {high}" if high is not None else f"{low} or more"
        _CONTEXT_FAULTS.append(
            f"{name}={value} is outside {bounds}. Skein ignores it. The default is {default}."
        )
        return default
    return value


# Counts messages, not tokens. 0 is refused: the SDK then clears the history
# on each reduction.
CONTEXT_WINDOW_MESSAGES = _ctx_num("SKEIN_CONTEXT_WINDOW_MESSAGES", 40, int, low=1)
# A fault, not a fallback: read in silence, the old name works until the
# fallback is deleted, and the window then changes with no report.
if os.getenv("SKEIN_CONTEXT_WINDOW") is not None:
    _CONTEXT_FAULTS.append("SKEIN_CONTEXT_WINDOW was renamed. Set SKEIN_CONTEXT_WINDOW_MESSAGES.")
# The share of the oldest messages that one summary replaces. The SDK clamps to
# the same bounds, so this is the number in effect.
CONTEXT_SUMMARY_RATIO = _ctx_num("SKEIN_CONTEXT_SUMMARY_RATIO", 0.3, float, low=0.1, high=0.8)
# Recent messages that are never summarized. If this is too high, the SDK finds
# nothing to summarize and cuts the largest text blocks.
CONTEXT_PRESERVE_RECENT = _ctx_num("SKEIN_CONTEXT_PRESERVE_RECENT", 10, int, low=0, high=1000)
# Has no effect on a stored chat: a restore starts after these messages
# (agents/team_agent.py::_conversation_manager).
CONTEXT_PIN_FIRST = _ctx_num("SKEIN_CONTEXT_PIN_FIRST", 0, int, low=0, high=1000)
# Compress before the context is full, at 70% of the model's tokens, not of
# CONTEXT_WINDOW_MESSAGES. The SDK assumes 200k tokens for a model it does not
# know, so a small local model needs context_tokens in its entry.
CONTEXT_PROACTIVE = _flag("SKEIN_CONTEXT_PROACTIVE", False)

CORS_ORIGINS = [
    o.strip()
    for o in os.getenv("SKEIN_CORS_ORIGINS", "http://localhost:3000").split(",")
    if o.strip()
]

# The team's zone: the hour of a ritual, and which day "today" is. Stored times
# stay UTC. An IANA name: "EST" is UTC-5 all year, and rituals run an hour late
# in summer. A bad zone gives UTC and a report.
TZ_NAME = os.getenv("SKEIN_TZ", "").strip() or "UTC"
TZ_ERROR = ""
# The rejected value, for the boot log only: every signed-in user reads
# TZ_ERROR.
TZ_REJECTED = ""
# tzinfo, not ZoneInfo: ZoneInfo("UTC") needs tzdata too. On an image without
# it, the fallback below raises, and the whole API is down.
TZ: tzinfo = UTC


def _zone(name: str) -> tzinfo:
    """The configured zone, or a raise this module's caller turns into a
    fault. Region/City or exactly UTC, because tzdata ALSO carries fixed-offset
    keys: ZoneInfo("EST") resolves happily and is UTC-5 all year, so a team
    that writes the abbreviation they say out loud gets rituals an hour late
    for the eight months of DST, with /api/health reporting green."""
    if name != "UTC" and "/" not in name:
        raise ValueError(name)
    return ZoneInfo(name)


try:
    TZ = _zone(TZ_NAME)
except ValueError:
    TZ_REJECTED = TZ_NAME
    TZ_ERROR = (
        "SKEIN_TZ is not an IANA Region/City time zone name. Set a name like"
        " America/New_York. An abbreviation like EST is a fixed offset and ignores"
        " daylight time. Skein uses UTC until you correct the value."
    )
    TZ_NAME, TZ = "UTC", UTC
except (ZoneInfoNotFoundError, KeyError, OSError):
    # A name with no data and a host with no zone data need different fixes. A
    # name that every zone database has tells them apart.
    TZ_REJECTED = TZ_NAME
    try:
        ZoneInfo("America/New_York")
        TZ_ERROR = (
            "SKEIN_TZ names a time zone this host has no data for."
            " Check the spelling against the IANA database."
            " Skein uses UTC until you correct the value."
        )
    except (ZoneInfoNotFoundError, KeyError):
        TZ_ERROR = (
            "This host has no time zone database, so Skein cannot use SKEIN_TZ."
            " Install the tzdata package in the image."
            " Skein uses UTC until you correct the value."
        )
    TZ_NAME, TZ = "UTC", UTC

# Once an agent has spent this many tokens today, the runner starts no new turn
# for it (services/usage.py). 0: no limit. Tokens, not dollars: a model with no
# price costs NULL, so a dollar limit never applies to it.
AGENT_DAILY_TOKENS = _ctx_num("SKEIN_AGENT_DAILY_TOKENS", 0, int, low=0, high=100_000_000)
# The provider's socket timeout ends a silent call. This bounds a turn that
# makes progress and never finishes. 0 is out of range and gives the default.
AGENT_RUN_SECONDS = _ctx_num("SKEIN_AGENT_RUN_SECONDS", 300, int, low=30, high=3600)
# The SDK checks these between steps, so the turn ends cleanly. The wall clock
# above is for a turn that is stuck in one step.
AGENT_RUN_TURNS = _ctx_num("SKEIN_AGENT_RUN_TURNS", 30, int, low=1, high=500)
AGENT_RUN_TOKENS = _ctx_num("SKEIN_AGENT_RUN_TOKENS", 200_000, int, low=1_000, high=10_000_000)
# A larger tool result in a chat is stored, and the context keeps a preview and
# a tool to read the rest. 0: off. Not for the wake runner or a persona with
# its own tool list (team_agent._offloader_plugins).
OFFLOAD_RESULT_TOKENS = _ctx_num("SKEIN_OFFLOAD_RESULT_TOKENS", 2500, int, low=0, high=1_000_000)
OFFLOAD_PREVIEW_TOKENS = _ctx_num("SKEIN_OFFLOAD_PREVIEW_TOKENS", 1000, int, low=0, high=1_000_000)
if OFFLOAD_RESULT_TOKENS and OFFLOAD_PREVIEW_TOKENS >= OFFLOAD_RESULT_TOKENS:
    # The SDK plugin refuses the pair, and then every chat turn fails.
    _CONTEXT_FAULTS.append(
        "SKEIN_OFFLOAD_PREVIEW_TOKENS must be less than SKEIN_OFFLOAD_RESULT_TOKENS."
        " Skein ignores both. The defaults are 1000 and 2500."
    )
    OFFLOAD_RESULT_TOKENS, OFFLOAD_PREVIEW_TOKENS = 2500, 1000
# The daily limit of delegation wakes, for the whole workspace. Not 0 by
# default: a wake does not need the allowlist below, and a strong caller can
# create new agent names, so one loop makes an unlimited bill.
AGENT_WAKES_PER_DAY = _ctx_num("SKEIN_AGENT_WAKES_PER_DAY", 24, int, low=0, high=10000)
# After the last _ctx_num: a fault from a later call is reported nowhere.
CONTEXT_STRATEGY_ERROR = " ".join(_CONTEXT_FAULTS)
# The agents that the runner can wake on its schedule. Empty: none. A list, not
# every agent with open work: that grows each time someone delegates to a new
# name.
AGENT_RUNNER = [a.strip() for a in os.getenv("SKEIN_AGENT_RUNNER", "").split(",") if a.strip()]

# The background jobs (services/jobs.py). Several processes can run it: run_job
# leases each firing.
SCHEDULER_ENABLED = _flag("SKEIN_SCHEDULER", True)

# The team's MCP servers, a JSON list: [{"name": "github", "url":
# "https://.../mcp/", "auth_token_env": "GITHUB_MCP_TOKEN"}]. A fault is only
# in the log (agents/mcp_tools.py), not on /api/health.
MCP_SERVERS, MCP_SERVERS_ERROR, MCP_SERVERS_SOURCE = _structured("SKEIN_MCP_SERVERS")

# OTLP endpoint, such as http://jaeger:4318. Empty: off.
OTEL_ENDPOINT = os.getenv("SKEIN_OTEL_ENDPOINT", "")

# Tools from strands-agents-tools, such as "calculator,current_time". Only the
# names in agents/extra_tools.py load.
EXTRA_TOOLS = tuple(t.strip() for t in os.getenv("SKEIN_EXTRA_TOOLS", "").split(",") if t.strip())

# How a caller proves who they are (routes/deps.py, main.py::_perimeter_auth).
#   trusted-header  the X-User header, which anyone can type. For development on
#                   a trusted network. A personal API key is the only strong
#                   identity.
#   api-key         a personal API key is the only credential.
#   oidc            people send a token from the identity provider (app/oidc.py),
#                   and automation sends a personal API key.
# An unknown mode refuses every /api request that needs an identity: a typo of
# "oidc" must not open the deployment. Unset is api-key for the same reason
# (tests/test_auth_modes.py).
AUTH_MODES = ("trusted-header", "api-key", "oidc")
AUTH_MODE = os.getenv("SKEIN_AUTH_MODE", "api-key").strip().lower() or "api-key"
# The Fernet key that seals each person's credentials
# (services/credentials.py). In the Secret only: every backup holds the sealed
# column. Unset, a personal MCP token is refused.
CREDENTIAL_KEY = os.getenv("SKEIN_CREDENTIAL_KEY", "").strip()
# How many trusted proxies add to X-Forwarded-For. An OpenShift router is 1. At
# 0, everyone behind a router shares one sign-in limit. Too high, a caller can
# choose the address that their limit is counted on, so a bad value gives 0.
try:
    TRUST_PROXY_HOPS = max(0, int(os.getenv("SKEIN_TRUST_PROXY_HOPS", "").strip() or 0))
except ValueError:
    TRUST_PROXY_HOPS = 0

# THREAD_POOL runs each sync route and run_in_threadpool call. TOOL_THREADS
# runs each sync agent tool, and has its own number because Python's default
# grows with the CPU count. The database pool grows with both
# (db.py::_max_size).
#
# The defaults have no PostgreSQL measurement behind them, so measure before a
# change. The floor is 2: with one thread, a tool that waits on the pool never
# ends.
try:
    THREAD_POOL = max(2, int(os.getenv("SKEIN_THREAD_POOL", "").strip() or 8))
except ValueError:
    THREAD_POOL = 8
try:
    TOOL_THREADS = max(2, int(os.getenv("SKEIN_TOOL_THREADS", "").strip() or 16))
except ValueError:
    TOOL_THREADS = 16
AUTH_ERROR = ""
if AUTH_MODE not in AUTH_MODES:
    # Without the rejected value: callers with no identity read this in the
    # 503. main.py logs it.
    AUTH_ERROR = f"SKEIN_AUTH_MODE is not a known mode. Set it to one of: {', '.join(AUTH_MODES)}."

# The administrators, with the group in SKEIN_OIDC_ADMIN_GROUP. If neither is
# set, every key holder is one in trusted-header mode, because the operator
# mints each key, and nobody is in the other modes (routes/deps.py::_is_admin).
ADMINS = frozenset(a.strip() for a in os.getenv("SKEIN_ADMINS", "").split(",") if a.strip())

# Tokens are checked here, against the issuer's keys, without a sidecar.
OIDC_ISSUER = os.getenv("SKEIN_OIDC_ISSUER", "").strip().rstrip("/")
OIDC_AUDIENCE = os.getenv("SKEIN_OIDC_AUDIENCE", "").strip()
# empty: from the issuer's discovery document
OIDC_JWKS_URL = os.getenv("SKEIN_OIDC_JWKS_URL", "").strip()
OIDC_USERNAME_CLAIM = os.getenv("SKEIN_OIDC_USERNAME_CLAIM", "").strip() or "preferred_username"
OIDC_GROUPS_CLAIM = os.getenv("SKEIN_OIDC_GROUPS_CLAIM", "").strip() or "groups"
# Where the groups are: in the access token, or at the userinfo endpoint.
# Env-only, because it decides who is an administrator. An unknown value is
# refused below: read as "token", it drops every group.
OIDC_GROUPS_SOURCE = os.getenv("SKEIN_OIDC_GROUPS_SOURCE", "").strip() or "token"
OIDC_USERINFO_URL = os.getenv("SKEIN_OIDC_USERINFO_URL", "").strip()
OIDC_ADMIN_GROUP = os.getenv("SKEIN_OIDC_ADMIN_GROUP", "").strip()
# Browser sign-in, with PKCE. The web app is a public client, so there is no
# client secret. Empty: the API takes tokens, and the web app has no sign-in
# button.
OIDC_CLIENT_ID = os.getenv("SKEIN_OIDC_CLIENT_ID", "").strip()
OIDC_SCOPES = os.getenv("SKEIN_OIDC_SCOPES", "").strip() or "openid profile"
# empty: from the discovery document
OIDC_AUTHORIZE_URL = os.getenv("SKEIN_OIDC_AUTHORIZE_URL", "").strip()
OIDC_TOKEN_URL = os.getenv("SKEIN_OIDC_TOKEN_URL", "").strip()
# Seconds of clock difference to accept. PingFederate sets nbf to the issue
# time, so with 0 a server one second behind refuses each new token. A bad
# value gives the default, never 0.
try:
    OIDC_LEEWAY = int(os.getenv("SKEIN_OIDC_LEEWAY", "").strip() or 30)
except ValueError:
    OIDC_LEEWAY = 30
if OIDC_LEEWAY < 0:
    OIDC_LEEWAY = 30
if not AUTH_ERROR and AUTH_MODE == "oidc":
    if not OIDC_ISSUER:
        AUTH_ERROR = "SKEIN_AUTH_MODE=oidc requires SKEIN_OIDC_ISSUER"
    elif not OIDC_AUDIENCE:
        AUTH_ERROR = "SKEIN_AUTH_MODE=oidc requires SKEIN_OIDC_AUDIENCE"
    elif OIDC_GROUPS_SOURCE not in ("token", "userinfo"):
        AUTH_ERROR = "SKEIN_OIDC_GROUPS_SOURCE must be token or userinfo"

# One token for the whole API, in trusted-header mode only. It proves no
# identity (routes/deps.py::is_shared_token).
API_TOKEN = os.getenv("SKEIN_API_TOKEN", "")

# The secret in the calendar feed URL. Never the API token: calendar clients
# write the URL to logs. Empty: the feed is off, except in trusted-header mode
# without an API token.
ICS_TOKEN = os.getenv("SKEIN_ICS_TOKEN", "")

# Gitea's secret (HMAC-SHA256 of the raw body). Empty: the endpoint is off,
# because it moves tasks. Never the API token: every administrator of the
# repository can read it.
FORGE_WEBHOOK_SECRET = os.getenv("SKEIN_FORGE_WEBHOOK_SECRET", "")

# GitLab's token (X-Gitlab-Token). Empty: the endpoint is off. Never the Gitea
# secret: GitLab sends this in plain text on every request
# (docs/intent/gitlab-forge.md, D2).
GITLAB_WEBHOOK_TOKEN = os.getenv("SKEIN_GITLAB_WEBHOOK_TOKEN", "")
