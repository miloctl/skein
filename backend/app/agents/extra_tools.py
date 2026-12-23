"""Opt-in prebuilt tools from the strands-agents-tools package, loaded via
SKEIN_EXTRA_TOOLS (comma-separated names).

Only allowlisted tools can load, and the allowlist is deliberately small.
Excluded on security review, not oversight:
- shell/python_repl/file_read/file_write/editor/use_computer/mcp_client -
  arbitrary code/filesystem access; platform writes go through the service
  layer, with provenance, or not at all.
- http_request - a write-capable HTTP client is a third write path: it can
  POST to this platform's own REST API with a forged X-User, bypassing the
  authority matrix, the review gate, and agent provenance (and it has no
  SSRF egress filter).
- use_agent/use_llm - the model chooses provider + client_args (base_url),
  which allows exfiltrating context to an attacker-controlled endpoint.
- think - the model supplies model_provider and model_settings (still in
  strands-agents-tools 0.8.9), which runs a model call outside
  agents/team_agent.py::_model(), the one place that may choose a provider.
- workflow/diagram - model-controlled file paths (traversal) / subprocess.
- rss - the model chooses the URL and the request headers, with no egress
  filter: a forged X-User reads this platform's own API as anyone under
  trusted-header, and feedparser opens a local file path as a feed.
"""

import logging
from functools import lru_cache

log = logging.getLogger(__name__)

# name -> (module under strands_tools, attribute)
ALLOWED = {
    # No side effects: batch calls only tools already in the registry, which
    # stay gated. calculator needs 0.8.7 or later (the pyproject.toml floor):
    # before it, symbols("...", cls=N) runs the string with full builtins.
    "calculator": ("calculator", "calculator"),
    "current_time": ("current_time", "current_time"),
    "batch": ("batch", "batch"),
    "sleep": ("sleep", "sleep"),
}


@lru_cache(maxsize=1)
def extra_tools() -> tuple:
    from .. import config

    tools = []
    for name in config.EXTRA_TOOLS:
        spec = ALLOWED.get(name)
        if not spec:
            log.warning("extra tool %r refused: not in the allowlist %s", name, sorted(ALLOWED))
            continue
        module_name, attr = spec
        try:
            module = __import__(f"strands_tools.{module_name}", fromlist=[attr])
            obj = getattr(module, attr)
            # a TOOL_SPEC tool (batch) registers as its module, an @tool
            # function as itself
            if hasattr(module, "TOOL_SPEC") and not hasattr(obj, "tool_spec"):
                obj = module
            tools.append(obj)
            log.info("extra tool loaded: %s", name)
        except Exception as exc:
            log.warning("extra tool %s failed to load (%s) - skipped", name, exc)
    return tuple(tools)
