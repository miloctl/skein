#!/usr/bin/env bash
# Dependency advisories for the code that actually ships.
#
#   ./scripts/audit-deps.sh [backend|frontend|workplace|all]
#
# Every mode audits production dependencies only, so a dev-tool advisory
# never blocks an unrelated application release. Dev tools are left to the
# update bots: Dependabot for npm (.github/dependabot.yml), and Renovate for
# pip (renovate.json) once the Gitea instance enables it (TODO.md).
set -euo pipefail
cd "$(dirname "$0")/.."

mode="${1:-all}"

# npm audit consults a registry endpoint that answers 503 now and then. A
# 503 is not an advisory: retry it, then fail closed. A real advisory (exit 1
# with a report) fails at once - the retry never turns a finding into a pass.
npm_audit() {
    local dir="$1" attempt errors
    errors="$(mktemp)"
    for attempt in 1 2 3; do
        if (cd "$dir" && npm_config_fetch_timeout=60000 npm audit --omit=dev 2>"$errors"); then
            rm -f "$errors"; return 0
        fi
        if ! grep -Eq 'audit endpoint returned an error|Service Unavailable|ECONNRESET|ETIMEDOUT|EAI_AGAIN' "$errors"; then
            cat "$errors" >&2; rm -f "$errors"; return 1
        fi
        echo "npm audit endpoint unavailable (attempt $attempt of 3)" >&2
        [ "$attempt" -lt 3 ] && sleep $((attempt * 20))
    done
    cat "$errors" >&2; rm -f "$errors"
    echo "audit-deps: the npm audit endpoint stayed unavailable. Run the audit again later." >&2
    return 1
}

case "$mode" in
    backend | frontend | workplace | all) ;;
    *)
        echo "audit-deps.sh: unknown argument. Use backend, frontend, workplace, or all." >&2
        exit 2
        ;;
esac

# An accepted advisory hides a real one when its reason stops being true:
# test_release_contract.py checks the reasons. CVE-2026-137940 is a fault in
# Pillow's ImageMath, which nothing here uses, and no release has the fix.
pip_audit_accepted=(--ignore-vuln CVE-2026-137940)

if [ -d backend/.venv/bin ]; then
    export PATH="$PWD/backend/.venv/bin:$PATH"
fi

if [ "$mode" = "backend" ] || [ "$mode" = "all" ]; then
    # The lock the core image installs (backend/Dockerfile), not a fresh
    # compile: a fresh resolve picks newer versions than the image ships, so
    # an advisory against a shipped pin passes unseen.
    echo "== pip-audit (core production lock) =="
    pip-audit --requirement backend/requirements.lock --no-deps "${pip_audit_accepted[@]}"
fi

if [ "$mode" = "frontend" ] || [ "$mode" = "all" ]; then
    echo "== npm audit (core frontend production dependencies) =="
    npm_audit frontend
fi

if [ "$mode" = "workplace" ] || [ "$mode" = "all" ]; then
    echo "== pip-audit (workplace production lock) =="
    pip-audit --requirement examples/workplace-extension/requirements.lock --no-deps "${pip_audit_accepted[@]}"
    echo "== npm audit (workplace frontend production lock) =="
    npm_audit examples/workplace-extension
fi

echo "dependency audit passed ($mode)"
