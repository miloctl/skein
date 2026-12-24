"""Release metadata must not drift across the core and reference packages."""

import json
import os
import re
import tomllib
from importlib.util import find_spec
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from app.extensions import EXTENSION_API_VERSION, SKEIN_CORE_VERSION

ROOT = Path(__file__).resolve().parents[2]


def _toml(path: str) -> dict:
    return tomllib.loads((ROOT / path).read_text())


def _json(path: str) -> dict:
    return json.loads((ROOT / path).read_text())


def _lock_versions(path: str) -> dict[str, str]:
    versions = {}
    for line in (ROOT / path).read_text().splitlines():
        if line and not line[0].isspace() and "==" in line:
            name, version = line.split("==", 1)
            versions[canonicalize_name(name)] = version.split()[0]
    return versions


def test_core_release_and_extension_api_versions_are_synchronized():
    backend = _toml("backend/pyproject.toml")["project"]
    frontend = _json("frontend/package.json")
    frontend_lock = _json("frontend/package-lock.json")
    frontend_api = _json("frontend/packages/extension-api/package.json")

    assert backend["name"] == "skein-agents"
    assert backend["version"] == frontend["version"] == SKEIN_CORE_VERSION
    assert frontend["name"] == "@miloctl/skein-frontend-host"
    assert frontend["private"] is False
    assert frontend_lock["name"] == frontend["name"]
    assert frontend_lock["version"] == frontend["version"]
    assert frontend_lock["packages"][""]["name"] == frontend["name"]
    assert frontend_lock["packages"][""]["version"] == frontend["version"]
    assert frontend_api["name"] == "@miloctl/skein-extension-api"
    assert frontend["peerDependencies"]["@miloctl/skein-extension-api"] == frontend_api["version"]
    assert frontend["engines"]["node"] == "22.x"
    for package, directory in (
        (frontend, "frontend"),
        (frontend_api, "frontend/packages/extension-api"),
    ):
        assert package["repository"] == {
            "type": "git",
            "url": "git+https://github.com/miloctl/skein.git",
            "directory": directory,
        }
    # The frontend host packs new bytes every release, so its manifest names
    # the registry it publishes to. The extension API's 1.0.0 is PUBLISHED and
    # frozen: the workplace consumer integrity-locks its tarball and the
    # publish job refuses a same-version republish with different bytes, so a
    # manifest edit breaks the frontend contract and the next release. Its
    # publishConfig moves with the next API version; until then the publish
    # job's explicit --registry and --access make it inert.
    assert frontend["publishConfig"] == {
        "registry": "https://registry.npmjs.org",
        "access": "public",
    }
    assert frontend_api["publishConfig"] == {"registry": "https://npm.pkg.github.com"}
    assert frontend_api["license"] == "Apache-2.0"
    assert {"LICENSE", "NOTICE"} <= set(frontend["files"])
    assert {"LICENSE", "NOTICE"} <= set(frontend_api["files"])
    assert frontend_api["version"].removesuffix(".0") == EXTENSION_API_VERSION

    locked = {
        canonicalize_name(line.split("==", 1)[0])
        for line in (ROOT / "backend/requirements.lock").read_text().splitlines()
        if line and not line[0].isspace() and "==" in line
    }
    direct = {canonicalize_name(Requirement(value).name) for value in backend["dependencies"]}
    assert direct <= locked


def test_the_published_wheel_build_backend_is_pinned_exactly():
    requires = [
        Requirement(value) for value in _toml("backend/pyproject.toml")["build-system"]["requires"]
    ]
    assert requires
    for requirement in requires:
        assert [spec.operator for spec in requirement.specifier] == ["=="], str(requirement)


def test_core_dependency_metadata_requires_fixed_urllib3():
    requirements = {
        canonicalize_name(requirement.name): requirement
        for requirement in map(
            Requirement, _toml("backend/pyproject.toml")["project"]["dependencies"]
        )
    }
    assert "urllib3" in requirements
    assert "2.7.0" not in requirements["urllib3"].specifier
    assert "2.8.0" in requirements["urllib3"].specifier


def test_core_image_installs_and_audits_the_hashed_lock():
    lock = (ROOT / "backend/requirements.lock").read_text()
    pins = [line for line in lock.splitlines() if line and not line[0].isspace()]
    assert pins
    # a pin line with no trailing continuation carries no hash, and
    # pip --require-hashes then refuses the whole core image build
    assert [line for line in pins if not line.endswith(" \\")] == []
    dockerfile = (ROOT / "backend/Dockerfile").read_text()
    assert "--generate-hashes --output-file backend/requirements.lock" in dockerfile
    assert "pip install --no-cache-dir --require-hashes -r requirements.lock" in dockerfile
    audit = (ROOT / "scripts/audit-deps.sh").read_text()
    assert "pip-audit --requirement backend/requirements.lock --no-deps" in audit
    assert "uv pip compile" not in audit


def test_an_accepted_advisory_holds_only_while_its_reasons_do():
    """scripts/audit-deps.sh accepts CVE-2026-137940 for two reasons: no
    Pillow release has the fix, and nothing here uses ImageMath, the module
    with the fault. When either stops being true, the acceptance hides a real
    advisory."""
    audit = (ROOT / "scripts/audit-deps.sh").read_text()
    if "CVE-2026-137940" not in audit:
        return
    for lock in ("backend/requirements.lock", "examples/workplace-extension/requirements.lock"):
        assert _lock_versions(lock)["pillow"] == "13.0.0", f"{lock} moved: remove the acceptance"
    # strands_tools is the one other installed package that requires Pillow
    strands_tools = find_spec("strands_tools")
    assert strands_tools and strands_tools.origin
    for root in (
        ROOT / "backend/app",
        ROOT / "examples/workplace-extension/backend/src",
        Path(strands_tools.origin).parent,
    ):
        sources = list(root.rglob("*.py"))
        assert sources, f"{root} holds no code to check"
        assert [str(path) for path in sources if "ImageMath" in path.read_text()] == []


def test_workplace_image_installs_the_core_wheel_by_digest():
    declared = _toml("backend/pyproject.toml")["project"]["version"]
    lock = (ROOT / "examples/workplace-extension/skein-agents.lock").read_text()
    pins = re.findall(r"^skein-agents==(\S+) \\\n    --hash=sha256:[0-9a-f]{64}$", lock, re.M)
    assert pins == [declared]
    dockerfile = (ROOT / "examples/workplace-extension/deployment/Dockerfile").read_text()
    assert "--no-index --find-links /tmp/skein" in dockerfile
    assert "--require-hashes -r /tmp/skein-agents.lock" in dockerfile
    # a wheel path on a pip line installs with no digest check at all
    commands = [
        command
        for line in dockerfile.replace("\\\n", " ").splitlines()
        for command in line.split("&&")
        if "pip install" in command
    ]
    assert len(commands) == 3
    for command in commands:
        assert "skein_agents-" not in command, command
    # the contracts stage their own wheel, so each repins its copy of the lock
    for relative in (
        "scripts/reference-images-contract.sh",
        "examples/workplace-extension/scripts/local-contract.sh",
    ):
        assert "--hash=sha256:$core_digest" in (ROOT / relative).read_text(), relative


@pytest.mark.parametrize(
    "path",
    [
        "backend/requirements.lock",
        "examples/workplace-extension/requirements.lock",
        "examples/workplace-extension/requirements-test.lock",
    ],
)
def test_locked_mcp_dependencies_match_the_runtime_contract(path):
    locked = _lock_versions(path)
    requirements = {
        canonicalize_name(requirement.name): requirement
        for requirement in map(
            Requirement, _toml("backend/pyproject.toml")["project"]["dependencies"]
        )
    }
    for name in ("mcp", "strands-agents", "strands-agents-tools", "httpx2", "httpx"):
        assert locked[name] in requirements[name].specifier, (path, name, locked[name])
    assert locked["mcp-types"] == locked["mcp"]


def test_the_source_fallback_version_matches_the_packaged_version():
    """A tree with no installed distribution reports this literal as its own
    version, and every module compatibility range is checked against it. A
    stale literal refuses a valid private package with no other symptom, so
    the release bump moves every packaged version together."""
    from app.extensions.contracts import FALLBACK_CORE_VERSION

    core = _toml("backend/pyproject.toml")["project"]["version"]
    assert core == FALLBACK_CORE_VERSION
    # skein-cli is its own distributable with its own build-system. A bump that
    # leaves it out lets it drift a release behind unnoticed.
    assert _toml("cli/pyproject.toml")["project"]["version"] == core


def test_reference_extension_metadata_uses_owned_compatibility_literals():
    manifest = _toml("examples/workplace-extension/extension.toml")["extension"]
    backend_package = _toml("examples/workplace-extension/pyproject.toml")["project"]
    frontend_package = _json("examples/workplace-extension/frontend/package.json")
    workplace_package = _json("examples/workplace-extension/package.json")
    workplace_lock = _json("examples/workplace-extension/package-lock.json")
    source = (ROOT / "examples/workplace-extension/backend/src/atlas_skein/module.py").read_text()
    frontend_source = (ROOT / "examples/workplace-extension/frontend/index.tsx").read_text()

    assert backend_package["version"] == manifest["version"]
    assert frontend_package["version"] == manifest["version"]
    assert workplace_package["version"] == manifest["version"]
    assert workplace_lock["version"] == manifest["version"]
    assert workplace_lock["packages"][""]["version"] == manifest["version"]
    assert workplace_package["engines"] == {"node": "22.x"}
    assert workplace_lock["packages"][""]["engines"] == {"node": "22.x"}

    test_dependencies = {
        canonicalize_name(Requirement(value).name)
        for value in backend_package["optional-dependencies"]["test"]
    }
    assert {"pytest", "httpx2", "mypy", "pip-audit"} <= test_dependencies
    test_lock = _lock_versions("examples/workplace-extension/requirements-test.lock")
    production_lock = _lock_versions("examples/workplace-extension/requirements.lock")
    assert test_dependencies <= test_lock.keys()
    assert {"skein-agents", "atlas-skein-extension"}.isdisjoint(test_lock)
    shared = test_lock.keys() & production_lock.keys()
    assert {name: test_lock[name] for name in shared} == {
        name: production_lock[name] for name in shared
    }

    test_input = (ROOT / "examples/workplace-extension/requirements-test.in").read_text()
    core_version = _toml("backend/pyproject.toml")["project"]["version"]
    assert test_input.splitlines() == [
        "-c requirements.lock",
        f"./dist/skein_agents-{core_version}-py3-none-any.whl",
        f"./dist/atlas_skein_extension-{manifest['version']}-py3-none-any.whl[test]",
    ]

    host_package = _json("frontend/package.json")
    for name in ("next", "react", "react-dom"):
        assert workplace_package["dependencies"][name] == host_package["dependencies"][name]
    assert workplace_package["overrides"] == host_package["overrides"]
    for name in ("@miloctl/skein-extension-api", "@miloctl/skein-frontend-host"):
        locked = workplace_lock["packages"][f"node_modules/{name}"]
        assert locked["integrity"].startswith("sha512-")
        assert not locked.get("link", False)
    assert (
        f"skein-agents>={manifest['minimum_core']},<{manifest['maximum_core_exclusive']}"
        in tuple(backend_package["dependencies"])
    )
    assert frontend_package["version"] == manifest["version"]
    for literal in (
        manifest["version"],
        manifest["extension_api"],
        manifest["minimum_core"],
        manifest["maximum_core_exclusive"],
    ):
        assert f'"{literal}"' in source
        assert f'"{literal}"' in frontend_source


def test_chat_sdk_graph_is_pinned_in_both_builds():
    # Divergent snapshot/store implementations can loop on every chat update.
    # Both roots must resolve the graph exercised by the installed-package check.
    expected = {
        "@assistant-ui/react": "0.15.25",
        "@assistant-ui/react-markdown": "0.14.19",
        "@assistant-ui/core": "0.3.24",
        "@assistant-ui/store": "0.3.17",
        "@assistant-ui/tap": "0.9.21",
    }
    for root in ("frontend", "examples/workplace-extension"):
        assert (
            _json(f"{root}/package.json")["overrides"]["@assistant-ui/tap"]
            == expected["@assistant-ui/tap"]
        )
        packages = _json(f"{root}/package-lock.json")["packages"]
        for name, version in expected.items():
            versions = {
                entry["version"]
                for path, entry in packages.items()
                if path.endswith(f"/node_modules/{name}") or path == f"node_modules/{name}"
            }
            assert versions == {version}, f"{root}: {name}"


def test_extension_api_one_exports_exactly_the_documented_surface():
    """The 1.0 surface is frozen at release. A removal breaks installed
    packages; an addition is a new compatibility commitment. Both need a
    deliberate edit here and in docs/EXTENSIONS.md, not a drive-by export."""
    import app.extensions as extensions
    import app.main as main
    import app.public as public

    assert main.__all__ == ["create_app"]
    assert set(public.__all__) == {
        "BlockerView",
        "CommandContext",
        "CreateBlockerCommand",
        "CreatePromiseCommand",
        "CreateTaskCommand",
        "DomainEvent",
        "EventActor",
        "PublicError",
        "ResourceReference",
        "PromiseView",
        "TaskView",
        "UpdateBlockerCommand",
        "UpdatePromiseCommand",
        "UpdateTaskCommand",
        "WorkItems",
        "dispatch_events",
    }
    assert set(extensions.__all__) == {
        "EXTENSION_API_VERSION",
        "SKEIN_CORE_VERSION",
        "AppSettings",
        "ContextContribution",
        "EventContribution",
        "EventExecutionContext",
        "ExtensionMigration",
        "ExtensionRegistry",
        "ExtensionRouteServices",
        "ExtensionRouteServicesDep",
        "ExtensionStore",
        "ExtensionValidationError",
        "IdentityContribution",
        "JobContribution",
        "JobExecutionContext",
        "MigrationContribution",
        "PolicyContribution",
        "PolicyDecision",
        "PolicyEffect",
        "PolicyEngine",
        "PolicyInput",
        "PolicyResource",
        "PolicySubject",
        "RouteContribution",
        "RouteOperationContribution",
        "ServiceIdentityContribution",
        "SkeinModule",
        "SpecialistContribution",
        "ToolCallContext",
        "ToolContribution",
        "ToolExecution",
        "ToolHandlerContext",
        "WorkflowActionContext",
        "WorkflowActionContribution",
        "assert_import_boundary",
        "execute_tool",
        "registry_for",
        "run_job",
    }
    for package in (public, extensions):
        assert all(getattr(package, name, None) is not None for name in package.__all__)


def _pinned_actions(text: str) -> dict[str, str]:
    """action -> the one SHA it is pinned to; two SHAs for one action is a bug."""
    pins: dict[str, set[str]] = {}
    for action, sha in re.findall(r"uses:\s+([^@\s]+)@([0-9a-f]{40})", text):
        pins.setdefault(action, set()).add(sha)
    doubled = {action: shas for action, shas in pins.items() if len(shas) > 1}
    assert not doubled, doubled
    return {action: next(iter(shas)) for action, shas in pins.items()}


def test_release_workflows_publish_the_tested_artifacts_and_audit_workplace():
    gitea = (ROOT / ".gitea/workflows/ci.yml").read_text()
    github = (ROOT / ".github/workflows/ci.yml").read_text()
    publish = (ROOT / ".github/workflows/publish-release.yml").read_text()
    finalize = (ROOT / ".github/workflows/finalize-release.yml").read_text()
    releasing = (ROOT / "RELEASING.md").read_text()
    for workflow in (gitea, github):
        assert "actions/upload-artifact@" in workflow
        assert "actions/download-artifact@" in workflow
        assert "SKEIN_RELEASE_DIST:" in workflow
    weekly = (ROOT / ".gitea/workflows/weekly.yml").read_text()
    # Every side pins by SHA. The self-hosted Gitea runner is the one that
    # matters for supply chain, and a floating tag there moves under it.
    for action in re.findall(r"uses:\s+(\S+)", github + publish + gitea + weekly):
        assert re.search(r"@[0-9a-f]{40}$", action), action
    # Both sides pin the SAME SHA for the same action. Dependabot reaches only
    # .github, so a bump there must fail here until .gitea follows it.
    github_pins = _pinned_actions(github + publish + finalize)
    gitea_pins = _pinned_actions(gitea + weekly)
    for action in gitea_pins.keys() & github_pins.keys():
        assert gitea_pins[action] == github_pins[action], action

    assert 'tags: ["v*"]' not in github + gitea
    marker = (
        os.environ.get("SKEIN_RELEASE_MARKER_OVERRIDE")
        or (ROOT / ".github/release-version").read_text().strip()
    )
    declared = _toml("backend/pyproject.toml")["project"]["version"]
    # equal, not "unreleased or equal": the marker is the credential that makes
    # a commit publishable, and prepare-release.py::validate_version refuses a
    # non-X.Y.Z marker as its previous version, so a resting sentinel would
    # brick the one script authorized to write this file.
    assert marker == declared
    assert "\n  publish:" not in gitea
    assert "PACKAGE_TOKEN" not in gitea + github
    # THE regression pin for 2026-08-30: no publication decision may read
    # push-range state. The marker-diff trigger could not publish a release
    # whose gates failed, because the commit that fixed them did not touch the
    # marker. ci.yml publishes nothing at all now.
    assert "github.event.before" not in github + publish + finalize
    # both dispatch paths judge a run through the same validator, and both
    # name it the same way - RELEASE_RUN_ID, the only variable it now reads
    assert finalize.count("scripts/validate_release_run.py") == 1
    assert "RELEASE_RUN_ID: ${{ inputs.release_run_id }}" in finalize
    assert "RELEASE_RUN_ID: ${{ inputs.release_run_id }}" in publish
    assert "RETRY_RUN_ID" not in publish + finalize
    assert "environment: release-finalization" in finalize
    assert "publish-pypi:" not in github
    assert "publish-npm:" not in github
    assert "release-guard:" not in github
    assert "retention-days: 90" in github

    # publication names a green run, and binds it to a reviewed declaration
    assert "workflow_dispatch:" in publish
    assert "release_run_id:" in publish
    assert "version:" in publish
    assert "scripts/validate_release_run.py" in publish
    assert 'git show "$RELEASE_SHA:.github/release-version"' in publish
    assert 'git show "$RELEASE_SHA:backend/pyproject.toml"' in publish
    assert 'git merge-base --is-ancestor "$RELEASE_SHA" origin/main' in publish
    # a tag forbids, it never permits
    assert 'git ls-remote --exit-code --tags origin "refs/tags/v$VERSION"' in publish
    assert "already finalized" in publish
    # inputs reach the shell through env, never interpolated into a run: body
    assert "${{ inputs.version }}" not in re.sub(r"(?m)^\s*VERSION: .*$", "", publish)
    # one version at a time, whichever run is named
    assert publish.count("group: release-publish") == 2
    assert publish.count("cancel-in-progress: false") == 2
    assert "artifact_run_id:" in publish
    assert "artifact_id:" in publish
    assert publish.count("needs: verify") == 2

    assert "publish-pypi:" in publish
    assert "environment: pypi" in publish
    assert "id-token: write" in publish
    assert 'version: "0.11.11"' in publish
    assert "pypi-dist" in publish
    # every artifact download names the validated run, and by artifact ID -
    # the name fallback went with the guard that could leave the ID empty
    assert publish.count("run-id: ${{ needs.verify.outputs.artifact_run_id }}") == 2
    assert publish.count("artifact-ids: ${{ needs.verify.outputs.artifact_id }}") == 2
    # artifact-ids enters download-artifact's multi-artifact path even for one
    # ID. Flattening is load-bearing: without it the archives land under
    # dist/release-packages/, and the publishers' dist/*.tgz glob is literal.
    # verify flattens a third copy for the template check, which inspects the
    # directory with iterdir.
    assert publish.count("merge-multiple: true") == 3
    # The template ships from the release commit. Its lock must pin the exact
    # tarballs this run publishes, checked before either publisher can start.
    assert "artifact-ids: ${{ steps.release.outputs.artifact_id }}" in publish
    assert "run-id: ${{ steps.release.outputs.artifact_run_id }}" in publish
    template = 'git show "$RELEASE_SHA:examples/workplace-extension/package-lock.json"'
    assert template in publish
    assert "scripts/verify_release_packages.py template artifact" in publish
    assert (
        publish.index('git merge-base --is-ancestor "$RELEASE_SHA" origin/main')
        < publish.index("scripts/verify_release_packages.py template")
        < publish.index("publish-pypi:")
    )
    assert "name: release-packages" not in publish
    assert publish.count("actions: read") == 3
    assert "uv publish --trusted-publishing always --check-url https://pypi.org/simple/" in publish

    assert "publish-npm:" in publish
    assert "environment: npm" in publish
    # OIDC trusted publishing, as PyPI: no registry token and no packages scope
    assert "packages: write" not in publish
    assert "NODE_AUTH_TOKEN" not in publish
    assert "https://registry.npmjs.org" in publish
    assert "npm.pkg.github.com" not in publish
    assert re.search(r"npm install -g npm@11\.\d+\.\d+", publish)
    assert "--access public" in publish
    assert "secrets.GITHUB_TOKEN" in publish
    assert "dist.integrity" in publish
    assert "E404|404 Not Found" in publish
    assert "for attempt in 1 2 3" in publish
    assert "publish_package ./dist/miloctl-skein-extension-api-*.tgz" in publish
    assert "publish_package ./dist/miloctl-skein-frontend-host-*.tgz" in publish
    assert publish.index("miloctl-skein-extension-api-*.tgz") < publish.index(
        "miloctl-skein-frontend-host-*.tgz"
    )

    # The PyPI Trusted Publisher names ONE workflow file. Moving the publisher
    # without re-registering it breaks the OIDC exchange on the next release,
    # and nothing else in the suite compares the two.
    assert "id-token: write" in publish and "id-token: write" not in github
    workflow_line = re.search(r"^Workflow: (\S+)$", releasing, re.M)
    assert workflow_line and workflow_line.group(1) == "publish-release.yml"
    assert "ghcr.io" not in github
    assert "reviewed release pull request" in releasing
    assert "python3.12 scripts/prepare-release.py X.Y.Z" in releasing
    assert "printf '" not in releasing
    assert "pypi` and `npm` environments" in releasing
    assert "`finalize-release` workflow" in releasing
    assert "`release-finalization` environment" in releasing
    assert "original release run ID" in releasing
    assert "original artifact" in releasing
    assert "./scripts/audit-deps.sh workplace" in (ROOT / ".gitea/workflows/weekly.yml").read_text()


def test_ci_admin_database_url_is_scoped_to_database_contract_steps():
    workflows = {
        ".github/workflows/ci.yml": {"Backend package contract", "Frontend package contract"},
        ".gitea/workflows/ci.yml": {"Backend package contract", "Frontend package contract"},
    }
    for relative, expected in workflows.items():
        jobs = yaml.safe_load((ROOT / relative).read_text())["jobs"]
        extension = jobs["extension-contracts"]
        assert "SKEIN_DATABASE_URL" not in extension.get("env", {})
        actual = {
            step.get("name")
            for step in extension["steps"]
            if "SKEIN_DATABASE_URL" in step.get("env", {})
        }
        assert actual == expected

    e2e = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["e2e"]
    assert "SKEIN_DATABASE_URL" not in e2e.get("env", {})
    assert {
        step.get("name") for step in e2e["steps"] if "SKEIN_DATABASE_URL" in step.get("env", {})
    } == set()
    for relative in ("frontend/playwright.config.ts", "frontend/playwright.oidc.config.ts"):
        text = (ROOT / relative).read_text()
        assert "env: BACKEND_ENV" in text
        assert "env: CLEAN_ENV" in text


def _jobs(relative: str) -> dict:
    return yaml.safe_load((ROOT / relative).read_text())["jobs"]


def test_ci_mirrors_run_the_same_services_and_uv():
    github = _jobs(".github/workflows/ci.yml")
    gitea = _jobs(".gitea/workflows/ci.yml")
    assert gitea.keys() == github.keys()
    # a job with no database on one side fails there on the first test that
    # connects, and only after the change has merged (Gitea runs on push)
    for name in github:
        assert gitea[name].get("services") == github[name].get("services"), name
    versions = [
        step.get("with", {}).get("version")
        for relative in (
            ".github/workflows/ci.yml",
            ".github/workflows/publish-release.yml",
            ".gitea/workflows/ci.yml",
            ".gitea/workflows/weekly.yml",
        )
        for job in _jobs(relative).values()
        for step in job["steps"]
        if step.get("uses", "").startswith("astral-sh/setup-uv@")
    ]
    # every job that installs the backend, plus the two publish steps
    assert len(versions) == 10
    assert set(versions) == {"0.11.11"}


def test_gitea_checkout_credential_stays_out_of_the_clone():
    for relative in (".gitea/workflows/ci.yml", ".gitea/workflows/weekly.yml"):
        for job in _jobs(relative).values():
            for step in job["steps"]:
                run = step.get("run", "")
                # interpolated into the script, it lands in a remote URL and
                # .git/config, where every later install script can read it
                assert "CI_CHECKOUT" not in run, (relative, step.get("name"))
                for call in re.findall(r"\bgit\b.*?\b(?:clone|fetch)\b", run):
                    assert call.startswith('git -c http.extraHeader="$auth" '), call
                if "CI_CHECKOUT" in str(step.get("env", {})):
                    assert not re.search(r"\b(npm|npx|pip|uv|python)\b|scripts/", run), (
                        relative,
                        step.get("name"),
                    )


def test_release_finalization_verifies_registry_bytes_before_tagging():
    workflow = (ROOT / ".github/workflows/finalize-release.yml").read_text()
    releasing = (ROOT / "RELEASING.md").read_text()
    parsed = yaml.safe_load(workflow)
    tag_job = parsed["jobs"]["tag"]
    assert "workflow_dispatch:" in workflow
    assert "release_run_id:" in workflow
    assert "push:" not in workflow
    for action in re.findall(r"uses:\s+(\S+)", workflow):
        assert re.search(r"@[0-9a-f]{40}$", action), action
    assert "cancel-in-progress: false" in workflow
    assert "actions: read" in workflow
    # the pull-back reads public npmjs.com, so no packages scope and no token
    assert "packages: read" not in workflow
    assert "NODE_AUTH_TOKEN" not in workflow
    assert "https://registry.npmjs.org" in workflow
    # GITHUB_TOKEN cannot grant the separate Workflows permission needed to
    # tag a commit that changes .github/workflows/*. The tag job's automatic
    # token stays read-only; one protected-environment PAT is persisted only
    # by checkout for the annotated-tag push.
    assert tag_job["permissions"] == {"contents": "read"}
    checkout = next(
        step for step in tag_job["steps"] if "actions/checkout@" in step.get("uses", "")
    )
    assert checkout["with"]["token"] == "${{ secrets.RELEASE_TAG_TOKEN }}"
    assert "RELEASE_TAG_TOKEN is not configured" in workflow
    assert "RELEASE_TAG_TOKEN" in releasing
    assert "Workflows: read and write" in releasing
    assert "release-finalization" in releasing
    assert "environment: release-finalization" in workflow
    assert "scripts/validate_release_run.py" in workflow
    assert "scripts/verify_release_packages.py inspect" in workflow
    assert "scripts/verify_release_packages.py compare" in workflow
    assert "artifact-ids:" in workflow
    # verify_release_packages uses iterdir, not a recursive walk; the selected
    # artifact must extract directly under artifact/, not artifact/release-packages/
    assert workflow.count("merge-multiple: true") == 1
    assert "needs.verify.outputs.release_sha" in workflow
    assert "git tag -a" in workflow
    assert 'git push origin "refs/tags/$TAG"' in workflow
    assert "--force" not in workflow
    assert "uv build" not in workflow


def test_dependency_installs_and_bots_carry_a_seven_day_cooldown():
    """FastAPI 0.142.1 broke boot the day it was published and CI installed
    it the same hour. Every unpinned install and every update bot waits a
    week, so a release pulled or patched in its first week never reaches a
    lock, a PR, or a test run."""
    cooldown = "--exclude-newer \"$(date -u -d '7 days ago' +%F)\""
    for path in (".github/workflows/ci.yml", ".gitea/workflows/ci.yml"):
        text = (ROOT / path).read_text()
        assert "pip install -e" not in text, f"{path} still installs the backend without a cooldown"
        installs = [line for line in text.splitlines() if "uv pip install" in line]
        assert len(installs) == 3, (
            f"{path}: expected the three backend installs, found {len(installs)}"
        )
        assert all(cooldown in line for line in installs), f"{path}: an install has no cooldown"
    dependabot = (ROOT / ".github/dependabot.yml").read_text()
    assert dependabot.count("package-ecosystem:") == dependabot.count("default-days: 7") == 2
    renovate = json.loads((ROOT / "renovate.json").read_text())
    assert renovate["minimumReleaseAge"] == "7 days"
    assert renovate["minimumReleaseAgeBehaviour"] == "timestamp-required"
