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


def _name_from_filename(path: Path) -> str:
    return path.name.split("_", 1)[0]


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


class SelectInstalledDebsTests(unittest.TestCase):
    """Test querying installed ISO packages and filtering staged .deb files."""

    def test_queries_installed_packages_and_strips_multiarch_suffix(self):
        output = (
            "install ok installed\tfrr\n"
            "install ok installed\tlibssl3:amd64\n"
            "deinstall ok config-files\told-pkg\n"
        )
        installed = vvi.query_installed_packages(
            "vyos",
            run=lambda *args, **kwargs: subprocess.CompletedProcess(
                [], 0, stdout=output, stderr=""
            ),
        )
        self.assertEqual(installed, frozenset({"frr", "libssl3"}))

    def test_query_failure_raises_runtime_error(self):
        with self.assertRaisesRegex(RuntimeError, "dpkg-query failed"):
            vvi.query_installed_packages(
                "vyos",
                run=lambda *args, **kwargs: subprocess.CompletedProcess(
                    [], 1, stdout="", stderr="container dead"
                ),
            )

    def test_selects_only_iso_installed_packages_and_new_kernel_image(self):
        with tempfile.TemporaryDirectory() as temporary:
            staged = Path(temporary) / "staged"
            for name in (
                "frr_10.7.1_amd64.deb",
                "frr-doc_10.7.1_all.deb",
                "strongswan-charon_6.0.7_amd64.deb",
                "charon-systemd_6.0.7_amd64.deb",
                "linux-image-6.18.66-1-vyos_6.18.66_amd64.deb",
                "linux-image-6.18.66-1-vyos-dbg_6.18.66_amd64.deb",
                "linux-perf-6.18.66-1-vyos_6.18.66_amd64.deb",
            ):
                _write_fake_deb(staged / name)

            installed = frozenset(
                {"frr", "charon-systemd", "linux-image-6.18.65-1-vyos"}
            )
            selected, skipped = vvi.select_installed_debs(
                staged, installed, read_name=_name_from_filename
            )

            self.assertEqual(
                selected,
                [
                    "charon-systemd_6.0.7_amd64.deb",
                    "frr_10.7.1_amd64.deb",
                    "linux-image-6.18.66-1-vyos_6.18.66_amd64.deb",
                ],
            )
            self.assertEqual(
                skipped,
                [
                    "frr-doc_10.7.1_all.deb",
                    "linux-image-6.18.66-1-vyos-dbg_6.18.66_amd64.deb",
                    "linux-perf-6.18.66-1-vyos_6.18.66_amd64.deb",
                    "strongswan-charon_6.0.7_amd64.deb",
                ],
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
                "--reinstall",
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

    def test_disable_kdump_kernel_hook_clears_executable_bit(self):
        commands: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        vvi.disable_kdump_kernel_hook("vyos", run=fake_run)

        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][:5], ["docker", "exec", "vyos", "sh", "-ec"])
        self.assertIn("chmod -x", commands[0][5])
        self.assertIn(vvi.KDUMP_KERNEL_HOOK, commands[0][5])

    def test_disable_kdump_kernel_hook_failure_raises_runtime_error(self):
        with self.assertRaisesRegex(RuntimeError, "failed to disable"):
            vvi.disable_kdump_kernel_hook(
                "vyos",
                run=lambda *args, **kwargs: subprocess.CompletedProcess(
                    [], 1, stdout="", stderr="permission denied"
                ),
            )

    def test_cli_returns_nonzero_on_install_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            staged = Path(temporary) / "staged"
            _write_fake_deb(staged / "a_1.0_amd64.deb")
            with (
                mock.patch.object(vvi, "wait_for_container", return_value="running"),
                mock.patch.object(
                    vvi,
                    "query_installed_packages",
                    return_value=frozenset({"a"}),
                ),
                mock.patch.object(
                    vvi, "read_package_name", side_effect=_name_from_filename
                ),
                mock.patch.object(vvi, "disable_kdump_kernel_hook") as mock_kdump,
                mock.patch.object(
                    vvi, "install_packages", side_effect=RuntimeError("boom")
                ),
            ):
                status = vvi.main(["install", "--staged", str(staged)])
            self.assertEqual(status, 1)
            mock_kdump.assert_called_once_with("vyos")

    def test_cli_skips_install_when_no_staged_packages_are_in_iso(self):
        with tempfile.TemporaryDirectory() as temporary:
            staged = Path(temporary) / "staged"
            _write_fake_deb(staged / "live-build_1.0_all.deb")
            with (
                mock.patch.object(vvi, "wait_for_container", return_value="running"),
                mock.patch.object(
                    vvi,
                    "query_installed_packages",
                    return_value=frozenset({"frr"}),
                ),
                mock.patch.object(
                    vvi, "read_package_name", side_effect=_name_from_filename
                ),
                mock.patch.object(vvi, "install_packages") as mock_install,
            ):
                status = vvi.main(["install", "--staged", str(staged)])
            self.assertEqual(status, 0)
            mock_install.assert_not_called()


if __name__ == "__main__":
    unittest.main()
