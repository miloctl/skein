"""Compare the maintenance pod with the backend Deployment it stands in for."""

import re
import sys
from pathlib import Path

import yaml


def _secret_keys(container: dict) -> set[tuple[str, str]]:
    references = [item.get("valueFrom", {}).get("secretKeyRef") for item in container["env"]]
    return {(item["name"], item["key"]) for item in references if item}


def faults(pod: dict, deployment: dict) -> list[str]:
    backend_spec = deployment["spec"]["template"]["spec"]
    (backend,) = backend_spec["containers"]
    spec = pod["spec"]
    (container,) = spec["containers"]
    metadata = pod["metadata"]
    checks = {
        # base/network-policy.yaml admits this label, and the Service does not select it
        "label": metadata["labels"] == {"app": "skein-maintenance"},
        "required SCC": metadata["annotations"].get("openshift.io/required-scc") == "restricted-v2",
        # the command of the image starts the application on a database that is
        # not fenced yet (deploy/k8s/README.md, restore step 7)
        "command": container.get("command") == ["sleep", "infinity"] and "args" not in container,
        "image digest": bool(re.search(r"@sha256:[0-9a-f]{64}$", container["image"])),
        "restart policy": spec.get("restartPolicy") == "Never",
        # never the bootstrap superuser, which is in the same Secret
        "database credentials": _secret_keys(container) == _secret_keys(backend),
        "service-account token": spec.get("automountServiceAccountToken") is False,
        "pod security": spec["securityContext"] == backend_spec["securityContext"],
        "volumes": spec["volumes"] == backend_spec["volumes"],
        "container security": container["securityContext"] == backend["securityContext"],
        "mounts": container["volumeMounts"] == backend["volumeMounts"],
        "resources": container["resources"] == backend["resources"],
    }
    return [name for name, ok in checks.items() if not ok]


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit("usage: validate_maintenance_pod.py POD BACKEND")
    (pod,) = yaml.safe_load_all(Path(sys.argv[1]).read_text())
    (deployment,) = (
        item
        for item in yaml.safe_load_all(Path(sys.argv[2]).read_text())
        if item["kind"] == "Deployment"
    )
    wrong = faults(pod, deployment)
    if wrong:
        raise AssertionError(f"The maintenance pod contract failed: {', '.join(wrong)}.")


if __name__ == "__main__":
    main()
