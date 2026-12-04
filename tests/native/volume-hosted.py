#!/usr/bin/env python3
"""Exercise scope switching on a disposable mounted APFS image on hosted CI."""
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from engine.lumen.service import dispatch


def hdiutil(*args):
    return subprocess.check_output(["/usr/bin/hdiutil", *args], text=True, timeout=30)


def exercise(lab):
    mount = lab / "external"
    mount.mkdir()
    home = lab / "home"
    home.mkdir()
    state = lab / "state"
    startup_file = home / "startup.dat"
    startup_file.write_bytes(b"a" * 4096)
    image = lab / "lumen-volume.sparseimage"
    hdiutil("create", "-size", "128m", "-fs", "APFS", "-volname", "Lumen Scope Fixture", "-type", "SPARSE", str(image))

    def browse(path, scope, refresh=False):
        return dispatch(state, {"cmd": "size_tree", "path": str(path), "scope": str(scope), "refresh": refresh},
                        local_home=home)

    try:
        hdiutil("attach", "-nobrowse", "-noverify", "-noautoopen", "-owners", "off", "-mountpoint", str(mount), str(image))
        assert mount.stat().st_dev != lab.stat().st_dev
        scope = mount / "Exports"
        scope.mkdir()
        external_file = scope / "fixture-video.mov"
        external_file.write_bytes(b"e" * 40_960)
        os.link(external_file, scope / "same-physical-file.mov")
        startup = browse(home, home)
        isolated = browse(scope, scope)
        assert startup["volume"]["total_bytes"] != isolated["volume"]["total_bytes"]
        assert isolated["scope_bytes"] == external_file.stat().st_blocks * 512
        assert len(isolated["largest_files"]) == 1
        assert Path(isolated["largest_files"][0]["path"]).parent == scope
        with patch("engine.lumen.space_tree.build_index", side_effect=AssertionError("same scope was walked again")):
            assert browse(home, home)["largest_files"] == startup["largest_files"]
            assert browse(scope, scope)["indexed_at"] == isolated["indexed_at"]

        hdiutil("detach", str(mount))
        assert not os.path.ismount(mount)
        # The mountpoint may remain. An empty directory must not expose the departed disk's snapshot.
        scope.mkdir(parents=True, exist_ok=True)
        disconnected = browse(scope, scope)
        assert disconnected["largest_files"] == []
        assert disconnected["volume"]["total_bytes"] == startup["volume"]["total_bytes"]
    finally:
        if os.path.ismount(mount):
            hdiutil("detach", str(mount))
    print("Hosted APFS image: independent capacity and rankings, warm scope switching, and cache rejection after eject verified.")


if __name__ == "__main__":
    if (platform.system() != "Darwin" or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"):
        raise SystemExit("A disposable GitHub-hosted Mac is required for the mounted-volume test.")
    with tempfile.TemporaryDirectory(prefix="lumen-volume-test-") as folder:
        exercise(Path(folder).resolve())
