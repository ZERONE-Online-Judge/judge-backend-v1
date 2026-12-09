"""Check private Core CA mounts for every caller before a deployment."""
import json
from pathlib import Path, PurePosixPath
import sys


SERVICES = ("api-blue", "api-green", "bundle-worker", "core-judge-worker")


def validate(config):
    checked = []
    for name in SERVICES:
        service = config.get("services", {}).get(name, {})
        env = service.get("environment", {})
        ca = env.get("CORE_JUDGE_CA_FILE")
        if not env.get("CORE_JUDGE_API_URL") or not ca:
            continue
        path = PurePosixPath(ca)
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError(f"{name}: Core CA path must be absolute")
        found = False
        for mount in service.get("volumes", []):
            if not isinstance(mount, dict) or mount.get("type") != "bind" or not mount.get("read_only"):
                continue
            target = PurePosixPath(mount.get("target", ""))
            if not target.is_absolute() or not path.is_relative_to(target):
                continue
            source = Path(mount.get("source", ""))
            if source.is_absolute() and source.joinpath(*path.relative_to(target).parts).is_file():
                found = True
                break
        if not found:
            raise ValueError(f"{name}: private Core CA requires a readable, read-only bind mount")
        checked.append(name)
    return {"core_judge_tls_mounts": checked}


if __name__ == "__main__":
    try:
        result = validate(json.load(sys.stdin))
    except (ValueError, TypeError, AttributeError) as error:
        print(f"Core Judge TLS deployment check failed: {error}", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(result))
