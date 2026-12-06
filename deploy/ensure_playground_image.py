"""Reuse only an attested runner image built from the complete tracked context."""

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import uuid

from playground_image import runner_image

ROOT = Path(__file__).resolve().parents[1]
RECEIPT = ROOT.parent / ".deploy/playground-runner-image.json"
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
LABEL = "org.zoj.judge.catalog.digest"
PROBE = """import ast,hashlib,json;from pathlib import Path
paths={'sandbox.py':'/opt/zoj-sandbox.py','judge_catalog.py':'/opt/judge_catalog.py'}
sources={k:Path(v).read_bytes() for k,v in paths.items()}
tree=ast.parse(sources['judge_catalog.py'])
digest=next(ast.literal_eval(n.value) for n in tree.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='CATALOG_DIGEST' for t in n.targets))
print(json.dumps({'catalog_digest':digest,'source_sha256':{k:hashlib.sha256(v).hexdigest() for k,v in sources.items()}},sort_keys=True))
"""


class VerificationError(RuntimeError):
    pass


def run(args, **kwargs):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=30, **kwargs).stdout


def context():
    """The clean Git tree defines every input copied into the build context."""
    tree = run(["git", "-C", str(ROOT), "rev-parse", "HEAD:playground"]).decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}", tree):
        raise VerificationError("Invalid tracked playground tree")
    if run(["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=all", "--", "playground"]).strip():
        raise VerificationError("Playground build context is not clean")
    files = {}
    entries = run(["git", "-C", str(ROOT), "ls-tree", "-rz", tree]).split(b"\0")
    for entry in filter(None, entries):
        metadata, relative = entry.split(b"\t", 1)
        mode, kind, blob = metadata.decode().split()
        relative = relative.decode()
        path = ROOT / "playground" / relative
        if (kind != "blob" or mode not in {"100644", "100755"}
                or path.is_symlink() or not stat.S_ISREG(path.stat().st_mode)
                or not path.resolve().is_relative_to((ROOT / "playground").resolve())):
            raise VerificationError("Unsupported playground build input")
        data = path.read_bytes()
        actual_blob = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        if actual_blob != blob:
            raise VerificationError("Playground source differs from its tracked tree")
        files[relative] = (mode, data)
    hashes = {name: {"mode": mode, "sha256": hashlib.sha256(data).hexdigest()}
              for name, (mode, data) in files.items()}
    source = {name: hashes[name]["sha256"] for name in ("sandbox.py", "judge_catalog.py")}
    parsed = ast.parse(files["judge_catalog.py"][1])
    digest = next(ast.literal_eval(node.value) for node in parsed.body
                  if isinstance(node, ast.Assign)
                  and any(isinstance(target, ast.Name) and target.id == "CATALOG_DIGEST" for target in node.targets))
    binding = {"schema": "zoj-playground-image/v1", "image": runner_image(),
               "catalog_digest": digest, "context_tree": tree,
               "context_sha256": hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest(),
               "source_sha256": source}
    return binding, files


def inspect_image(image):
    try:
        output = run(["docker", "image", "inspect", "--format",
                      '{"id":{{json .Id}},"labels":{{json .Config.Labels}}}', image])
        item = json.loads(output)
        return item if IMAGE_ID.fullmatch(item.get("id", "")) else None
    except (subprocess.SubprocessError, ValueError, TypeError):
        return None


def verify(binding, image):
    if not image or (image.get("labels") or {}).get(LABEL) != binding["catalog_digest"]:
        return False
    name = "zoj-playground-image-probe-" + uuid.uuid4().hex
    try:
        output = run(["docker", "run", "--rm", "--name", name, "--network", "none", "--read-only",
                      "--pids-limit", "32", "--memory", "256m", "--memory-swap", "256m",
                      "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true", "--user", "65534:65534",
                      "--entrypoint", "/usr/local/bin/python3.13", image["id"], "-I", "-B", "-c", PROBE])
        probe = json.loads(output)
        return probe == {"catalog_digest": binding["catalog_digest"], "source_sha256": binding["source_sha256"]}
    except subprocess.TimeoutExpired:
        # Only the unique, helper-owned probe can remain after a client timeout.
        try:
            run(["docker", "rm", "--force", name])
        except subprocess.SubprocessError:
            pass
        return False
    except (subprocess.SubprocessError, ValueError, TypeError):
        return False


def receipt_matches(path, binding, image):
    try:
        if path.is_symlink() or stat.S_IMODE(path.stat().st_mode) != 0o600:
            return False
        return json.loads(path.read_text()) == {**binding, "image_id": image["id"]}
    except (OSError, ValueError, TypeError):
        return False


def save_receipt(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        staged = Path(file.name)
        try:
            os.fchmod(file.fileno(), 0o600)
            file.write((json.dumps(value, sort_keys=True, indent=2) + "\n").encode())
            file.flush()
            os.fsync(file.fileno())
            os.replace(staged, path)
            directory = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            staged.unlink(missing_ok=True)


def ensure(receipt=RECEIPT, *, adopt_image=None, adopt_tree=None):
    binding, files = context()
    image = inspect_image(binding["image"])
    if adopt_image is not None:
        if (not IMAGE_ID.fullmatch(adopt_image) or binding["context_tree"] != adopt_tree
                or not image or image["id"] != adopt_image or not verify(binding, image)):
            raise VerificationError("Existing runner adoption did not match its pinned context and image")
    elif not (image and receipt_matches(receipt, binding, image) and verify(binding, image)):
        # Materialize only the exact tracked inputs: ignored bytecode/untracked
        # host files cannot silently become Docker COPY inputs.
        with tempfile.TemporaryDirectory(prefix="zoj-playground-build-") as directory:
            directory = Path(directory)
            for relative, (mode, data) in files.items():
                path = directory / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                path.chmod(int(mode, 8) & 0o777)
            subprocess.run(["docker", "build", "-f", str(directory / "Dockerfile.runner"),
                            "-t", binding["image"], str(directory)], check=True)
        image = inspect_image(binding["image"])
        if not verify(binding, image):
            raise VerificationError("Built runner image failed its catalog/source probe")
    # Refuse both a moving tag and source changes during a long build/probe.
    current = inspect_image(binding["image"])
    if not current or current["id"] != image["id"] or context()[0] != binding:
        raise VerificationError("Runner image or build context changed during verification")
    save_receipt(receipt, {**binding, "image_id": image["id"]})
    print("Verified playground runner: " + image["id"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, default=RECEIPT)
    parser.add_argument("--adopt-existing", action="store_true")
    parser.add_argument("--expected-image-id")
    parser.add_argument("--expected-context-tree")
    args = parser.parse_args()
    if args.adopt_existing != bool(args.expected_image_id and args.expected_context_tree):
        parser.error("Adoption requires --adopt-existing and both expected image/tree values")
    ensure(args.receipt, adopt_image=args.expected_image_id if args.adopt_existing else None,
           adopt_tree=args.expected_context_tree)


if __name__ == "__main__":
    try:
        main()
    except (VerificationError, subprocess.SubprocessError, OSError, ValueError, StopIteration, KeyError) as error:
        # Docker errors may contain credentials; never echo raw command output.
        raise SystemExit(str(error) if isinstance(error, VerificationError) else "Playground image verification failed")
