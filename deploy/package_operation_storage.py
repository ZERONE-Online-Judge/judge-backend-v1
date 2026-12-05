"""Reject an override that loses package-operation ownership across API swaps."""
import json
from pathlib import PurePosixPath
import sys


SERVICES = ("api-blue", "api-green", "notice-worker")


def validate(config):
    shared = None
    for name in SERVICES:
        service = config.get("services", {}).get(name, {})
        root = service.get("environment", {}).get("PACKAGE_OPERATION_ROOT")
        if (not isinstance(root, str) or not root.startswith("/") or str(PurePosixPath(root)) != root
                or root in {"/", "/tmp", "/var/tmp"} or root.startswith(("/tmp/", "/var/tmp/"))):
            raise ValueError("Package operation recovery requires an explicit persistent absolute root")
        mounts = [v for v in service.get("volumes", []) if isinstance(v, dict) and v.get("target") == root]
        if len(mounts) != 1 or mounts[0].get("type") != "volume" or mounts[0].get("read_only"):
            raise ValueError("Both API colors and notice-worker must share a writable named package volume")
        source = mounts[0].get("source")
        if not isinstance(source, str) or source not in config.get("volumes", {}):
            raise ValueError("Package operation volume must be declared and persistent")
        identity = (root, source)
        if shared is not None and identity != shared:
            raise ValueError("Package operation root and volume must match across both API colors and recovery worker")
        shared = identity
    return {"services": list(SERVICES), "persistent_package_operation_storage": True}


if __name__ == "__main__":
    try:
        result = validate(json.load(sys.stdin))
    except (ValueError, TypeError, AttributeError):
        print("Package operation storage contract failed; preserve the shared persistent named volume in overrides.", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(result))
