#!/usr/bin/env python3
"""Exercise Lumen against an actual npm cache in a disposable, offline home."""
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory


REPO = Path(__file__).resolve().parents[2]


def verify(lab, node, npm):
    home = lab / "home"
    home.mkdir()
    (lab / "tmp").mkdir()
    archive = lab / "fixture-1.0.0.tgz"
    with tarfile.open(archive, "w:gz") as package:
        payloads = {
            "package/package.json": b'{"name":"lumen-npm-fixture","version":"1.0.0","main":"index.js"}',
            "package/index.js": b'module.exports = "synthetic fixture";\n',
        }
        for path, content in payloads.items():
            info = tarfile.TarInfo(path)
            info.size = len(content)
            package.addfile(info, io.BytesIO(content))

    profile = lab / "npm-fixture.sb"
    profile.write_text("""(version 1)
(allow default)
(deny network*)
(deny file-write*)
(allow file-write* (subpath (param "LAB")) (literal "/dev/null"))
(deny file-read-data (subpath (param "USERDIR")))
(allow file-read-data (subpath (param "LAB")) (subpath (param "REPO"))
                      (subpath (param "NPMDIR")) (subpath (param "NODEDIR")))
""")
    sandbox = ["/usr/bin/sandbox-exec", "-D", f"LAB={lab}", "-D", f"USERDIR={Path.home()}",
               "-D", f"REPO={REPO}", "-D", f"NPMDIR={npm.parent.parent}", "-D", f"NODEDIR={node.parent}",
               "-f", profile]
    env = dict(
        PATH=f"{node.parent}:/usr/bin:/bin:/usr/sbin:/sbin",
        HOME=str(home), TMPDIR=str(lab / "tmp"), LC_ALL="C",
        LUMEN_INVENTORY_HOME=str(home), LUMEN_STATE_DIR=str(lab / "state"),
        NPM_CONFIG_CACHE=str(home / ".npm"), NPM_CONFIG_USERCONFIG=str(home / ".npmrc"),
        NPM_CONFIG_GLOBALCONFIG=str(lab / "global.npmrc"), NPM_CONFIG_OFFLINE="true",
        NPM_CONFIG_IGNORE_SCRIPTS="true", NPM_CONFIG_UPDATE_NOTIFIER="false",
        GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
    )

    def run(args, stdin=None):
        return subprocess.check_output([*sandbox, *args], env=env, cwd=lab, text=True, input=stdin, timeout=25)

    def npm_call(*args):
        return run([node, npm, *args])

    def bridge(command, **fields):
        stdout = run([sys.executable, "-I", "-B", REPO / "engine/bridge.py"],
                     json.dumps(dict(cmd=command, **fields)))
        reply = json.loads(stdout)
        if not reply.get("ok"):
            raise RuntimeError(reply.get("error"))
        return reply["data"]

    version = npm_call("--version").strip()
    npm_call("cache", "add", str(archive))
    original = archive.read_bytes()
    digest = hashlib.sha512(original).hexdigest()
    cache = home / ".npm/_cacache"
    blob = cache / "content-v2/sha512" / digest[:2] / digest[2:4] / digest[4:]
    assert blob.read_bytes() == original
    initial_keys = npm_call("cache", "ls").splitlines()
    assert any(archive.name in key for key in initial_keys)
    report = bridge("scan_local", startup=True)
    group, = [row for row in report["developer_caches"] if row["tool"] == "npm"]
    assert group["review_paths"] == [str(blob)]
    packed = bridge("run", action="quarantine", scan_id=report["scan_id"], paths=[str(blob)])["last_action"]
    assert packed["items"][0]["status"] == "quarantined", packed
    assert not blob.exists() and archive.read_bytes() == original
    assert npm_call("cache", "ls").splitlines() == initial_keys

    bridge("restore", batch_id=packed["batch_id"])
    assert blob.read_bytes() == original
    verification = npm_call("cache", "verify")
    assert re.search(r"Content verified:\s+1\b", verification), verification
    assert npm_call("cache", "ls").splitlines() == initial_keys
    print(f"npm {version}: real cache entry identified, quarantined, restored and verified offline.")


if __name__ == "__main__":
    node, npm = shutil.which("node"), shutil.which("npm")
    if not node or not npm:
        raise SystemExit("This integration test requires Node and npm.")
    with TemporaryDirectory(prefix="lumen-npm-runtime-") as folder:
        verify(Path(folder).resolve(), Path(node).resolve(), Path(npm).resolve())
