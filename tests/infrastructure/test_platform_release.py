"""发布脚本从命令行执行。测试只替换宿主机的 Docker 和 flock 命令。"""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/platform-release.sh"
IMAGE = "ghcr.io/kocotree/stocking-sheet-sync@sha256:" + "1" * 64


@pytest.fixture
def release(tmp_path):
    previous = "STOCK_SYNC_IMAGE=initial\n"
    for root in (tmp_path, tmp_path / ".candidate"):
        root.mkdir(exist_ok=True)
        (root / "compose.platform.yaml").write_text("old" if root == tmp_path else "new")
    (tmp_path / "release.env").write_text(previous)
    commands = tmp_path / "test-commands.sh"
    commands.write_text(
        """
flock() { return 0; }
docker() {
echo "$*" >> calls
case " $* " in
  *" ps "*) echo running ;;
  *" run "*) cat >/dev/null; test "$FAIL" != preflight ;;
  *" up "*) cat release.env >> started
            if grep -q 'sha256:' release.env && test "$FAIL" = start; then return 1; fi ;;
esac
}
"""
    )

    def run(*args, fail=""):
        return subprocess.run(
            ["bash", str(SCRIPT), IMAGE, *args],
            cwd=tmp_path,
            env={**os.environ, "BASH_ENV": str(commands), "FAIL": fail},
            capture_output=True,
            text=True,
        )

    return run


def test_verify_checks_candidate_without_touching_live_release(tmp_path, release):
    result = release("verify")
    assert result.returncode == 0, result.stderr
    assert " run " in (tmp_path / "calls").read_text()
    assert not (tmp_path / "started").exists()
    assert not (tmp_path / ".previous").exists()
    assert (tmp_path / "release.env").read_text() == "STOCK_SYNC_IMAGE=initial\n"
    assert (tmp_path / "compose.platform.yaml").read_text() == "old"


def test_failed_deploy_restores_manifests_and_restarts_previous_image(tmp_path, release):
    result = release("deploy", fail="start")
    assert result.returncode != 0
    assert (tmp_path / "compose.platform.yaml").read_text() == "old"
    assert (tmp_path / "release.env").read_text() == "STOCK_SYNC_IMAGE=initial\n"
    assert (tmp_path / "started").read_text().splitlines() == [
        f"STOCK_SYNC_IMAGE={IMAGE}",
        "STOCK_SYNC_IMAGE=initial",
    ]


@pytest.mark.parametrize("mode", ["verify", "deploy"])
def test_failed_preflight_never_switches_services(tmp_path, release, mode):
    assert release(mode, fail="preflight").returncode != 0
    assert " run " in (tmp_path / "calls").read_text()
    assert not (tmp_path / "started").exists()
    assert not (tmp_path / ".candidate/release.env").exists()
    assert (tmp_path / "release.env").read_text() == "STOCK_SYNC_IMAGE=initial\n"


def test_explicit_deploy_uses_digest_and_keeps_one_previous_release(tmp_path, release):
    assert release("deploy").returncode == 0
    assert (tmp_path / "started").read_text() == f"STOCK_SYNC_IMAGE={IMAGE}\n"
    assert (tmp_path / ".previous/release.env").read_text() == "STOCK_SYNC_IMAGE=initial\n"
    assert (tmp_path / ".previous/compose.platform.yaml").read_text() == "old"


def test_unknown_operation_cannot_trigger_deploy(tmp_path, release):
    assert release("invalid").returncode != 0
    assert not (tmp_path / "calls").exists()
