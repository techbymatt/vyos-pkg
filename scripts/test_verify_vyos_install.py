"""Unit tests for VyOS container package staging and installation (stdlib only)."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from . import verify_vyos_install as vvi
except ImportError:
    import verify_vyos_install as vvi


def _write_fake_deb(path: Path, content: bytes = b"deb") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _arch_from_filename(path: Path) -> str:
    stem = path.stem
    return stem.rsplit("_", 1)[1]


class StagePackagesTests(unittest.TestCase):
    """Test architecture-aware staging from unmerged producer directories."""

    def test_amd64_selects_amd64_and_all_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifacts = root / "packages"
            _write_fake_deb(artifacts / "deb-foo-amd64" / "foo_1.0_amd64.deb", b"a")
            _write_fake_deb(artifacts / "deb-foo-amd64" / "foo-data_1.0_all.deb", b"b")
            _write_fake_deb(artifacts / "deb-foo-arm64" / "foo_1.0_arm64.deb", b"c")
            dest = root / "staged"

            staged = vvi.stage_packages(
                artifacts, "amd64", dest, read_arch=_arch_from_filename
            )

            self.assertEqual(
                [path.name for path in staged],
                ["foo-data_1.0_all.deb", "foo_1.0_amd64.deb"],
            )
            self.assertEqual((dest / "foo_1.0_amd64.deb").read_bytes(), b"a")

    def test_arm64_includes_arm64_and_amd64_all_packages(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifacts = root / "packages"
            _write_fake_deb(artifacts / "deb-foo-amd64" / "foo_1.0_amd64.deb", b"a")
            _write_fake_deb(artifacts / "deb-foo-amd64" / "foo-data_1.0_all.deb", b"b")
            _write_fake_deb(artifacts / "deb-foo-arm64" / "foo_1.0_arm64.deb", b"c")
            dest = root / "staged"

            staged = vvi.stage_packages(
                artifacts, "arm64", dest, read_arch=_arch_from_filename
            )

            self.assertEqual(
                [path.name for path in staged],
                ["foo-data_1.0_all.deb", "foo_1.0_arm64.deb"],
            )

    def test_identical_duplicates_deduplicate_and_conflicting_bytes_fail(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifacts = root / "packages"
            _write_fake_deb(artifacts / "deb-a-amd64" / "shared_1.0_all.deb", b"same")
            _write_fake_deb(artifacts / "deb-b-amd64" / "shared_1.0_all.deb", b"same")
            staged = vvi.stage_packages(
                artifacts, "amd64", root / "staged", read_arch=_arch_from_filename
            )
            self.assertEqual([path.name for path in staged], ["shared_1.0_all.deb"])

            _write_fake_deb(artifacts / "deb-b-amd64" / "shared_1.0_all.deb", b"diff")
            with self.assertRaisesRegex(ValueError, "conflicting SHA256"):
                vvi.stage_packages(
                    artifacts, "amd64", root / "staged2", read_arch=_arch_from_filename
                )

    def test_arm64_all_package_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifacts = root / "packages"
            _write_fake_deb(artifacts / "deb-bad-arm64" / "bad_1.0_all.deb")
            with self.assertRaisesRegex(ValueError, "produced by amd64 only"):
                vvi.stage_packages(
                    artifacts, "arm64", root / "staged", read_arch=_arch_from_filename
                )

    def test_empty_selection_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            artifacts = root / "packages"
            _write_fake_deb(artifacts / "deb-foo-amd64" / "foo_1.0_amd64.deb")
            with self.assertRaisesRegex(ValueError, "no .deb packages found"):
                vvi.stage_packages(
                    artifacts, "arm64", root / "staged", read_arch=_arch_from_filename
                )


class WaitForContainerTests(unittest.TestCase):
    """Test systemd boot readiness polling for the VyOS container."""

    def test_waits_through_starting_until_running(self):
        responses = iter(
            [
                subprocess.CompletedProcess([], 0, stdout="true\n", stderr=""),
                subprocess.CompletedProcess([], 1, stdout="starting\n", stderr=""),
                subprocess.CompletedProcess([], 0, stdout="true\n", stderr=""),
                subprocess.CompletedProcess([], 0, stdout="running\n", stderr=""),
            ]
        )
        now = iter([0.0, 1.0, 2.0])
        sleeps: list[float] = []

        state = vvi.wait_for_container(
            "vyos",
            timeout=10.0,
            interval=1.0,
            run=lambda *args, **kwargs: next(responses),
            monotonic=lambda: next(now),
            sleep=sleeps.append,
        )

        self.assertEqual(state, "running")
        self.assertEqual(sleeps, [1.0])

    def test_accepts_degraded_and_logs_failed_units(self):
        commands: list[list[str]] = []
        responses = iter(
            [
                subprocess.CompletedProcess([], 0, stdout="true\n", stderr=""),
                subprocess.CompletedProcess([], 1, stdout="degraded\n", stderr=""),
                subprocess.CompletedProcess([], 0, stdout="0 loaded units\n", stderr=""),
            ]
        )

        def fake_run(cmd, **kwargs):
            commands.append(cmd)
            return next(responses)

        state = vvi.wait_for_container(
            "vyos", timeout=10.0, run=fake_run, monotonic=lambda: 0.0, sleep=lambda _: None
        )

        self.assertEqual(state, "degraded")
        self.assertEqual(
            commands[-1],
            ["docker", "exec", "vyos", "systemctl", "--failed", "--no-pager"],
        )

    def test_stopped_container_fails_with_logs(self):
        responses = iter(
            [
                subprocess.CompletedProcess([], 0, stdout="false\n", stderr=""),
                subprocess.CompletedProcess([], 0, stdout="boot error\n", stderr=""),
            ]
        )
        with self.assertRaisesRegex(RuntimeError, r"(?s)not running.*boot error"):
            vvi.wait_for_container(
                "vyos",
                timeout=10.0,
                run=lambda *args, **kwargs: next(responses),
                monotonic=lambda: 0.0,
                sleep=lambda _: None,
            )

    def test_timeout_fails_with_last_state(self):
        responses = iter(
            [
                subprocess.CompletedProcess([], 0, stdout="true\n", stderr=""),
                subprocess.CompletedProcess([], 1, stdout="initializing\n", stderr=""),
            ]
        )
        times = iter([0.0, 15.0])
        with self.assertRaisesRegex(RuntimeError, "timed out.*initializing"):
            vvi.wait_for_container(
                "vyos",
                timeout=10.0,
                run=lambda *args, **kwargs: next(responses),
                monotonic=lambda: next(times),
                sleep=lambda _: None,
            )


class InstallPackagesTests(unittest.TestCase):
    """Test apt-get update and noninteractive local .deb installation."""

    def test_runs_apt_update_then_installs_sorted_debs(self):
        commands: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        vvi.install_packages(
            "vyos",
            "/tmp/verify-debs/",
            ["b_1.0_amd64.deb", "a_1.0_all.deb"],
            run=fake_run,
        )

        self.assertEqual(len(commands), 2)
        self.assertEqual(
            commands[0],
            [
                "docker",
                "exec",
                "-e",
                "DEBIAN_FRONTEND=noninteractive",
                "vyos",
                "apt-get",
                "update",
            ],
        )
        self.assertEqual(
            commands[1],
            [
                "docker",
                "exec",
                "-e",
                "DEBIAN_FRONTEND=noninteractive",
                "vyos",
                "apt-get",
                "install",
                "--yes",
                "--no-install-recommends",
                "--allow-downgrades",
                "-o",
                "Dpkg::Options::=--force-confdef",
                "-o",
                "Dpkg::Options::=--force-confold",
                "/tmp/verify-debs/a_1.0_all.deb",
                "/tmp/verify-debs/b_1.0_amd64.deb",
            ],
        )

    def test_install_failure_raises_runtime_error(self):
        responses = iter(
            [
                subprocess.CompletedProcess([], 0),
                subprocess.CompletedProcess([], 100),
            ]
        )
        with self.assertRaisesRegex(RuntimeError, "exit status 100"):
            vvi.install_packages(
                "vyos",
                "/tmp/verify-debs",
                ["broken_1.0_amd64.deb"],
                run=lambda *args, **kwargs: next(responses),
            )

    def test_apt_update_failure_aborts_before_install(self):
        calls = 0

        def fake_run(cmd, **kwargs):
            nonlocal calls
            calls += 1
            return subprocess.CompletedProcess(cmd, 1)

        with self.assertRaisesRegex(RuntimeError, "apt-get update failed"):
            vvi.install_packages(
                "vyos", "/tmp/verify-debs", ["a_1.0_amd64.deb"], run=fake_run
            )
        self.assertEqual(calls, 1)

    def test_cli_returns_nonzero_on_install_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            staged = Path(temporary) / "staged"
            _write_fake_deb(staged / "a_1.0_amd64.deb")
            with (
                mock.patch.object(vvi, "wait_for_container", return_value="running"),
                mock.patch.object(
                    vvi, "install_packages", side_effect=RuntimeError("boom")
                ),
            ):
                status = vvi.main(["install", "--staged", str(staged)])
            self.assertEqual(status, 1)


if __name__ == "__main__":
    unittest.main()
