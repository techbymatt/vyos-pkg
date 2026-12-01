#!/usr/bin/env python3
"""Stage architecture-matched .deb artifacts and install them in a VyOS container.

Staging selects native packages for the target architecture plus any
Architecture: all packages produced by amd64 in the same run, deduplicating
identical copies and rejecting mismatched bytes. Installation waits for systemd
inside the running VyOS container to settle, queries the packages installed in
the VyOS ISO, refreshes APT indexes, and installs only the matching staged .deb
files noninteractively with apt-get.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

try:
    from .package_catalog import ARCHITECTURES
    from .package_layout import artifact_arch
    from .workflow_utils import cli_error
except ImportError:
    from package_catalog import ARCHITECTURES
    from package_layout import artifact_arch
    from workflow_utils import cli_error

READY_STATES = frozenset({"running", "degraded"})
BOOTING_STATES = frozenset({"initializing", "starting", ""})
KDUMP_KERNEL_HOOK = "/etc/kernel/postinst.d/kdump-tools"


def _read_deb_field(path: Path, field: str) -> str:
    """Return one required single-line Debian control field for a .deb file."""
    result = subprocess.run(
        ["dpkg-deb", "--field", str(path), field],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"dpkg-deb --field failed for {path}: {detail}")
    value = result.stdout.decode("utf-8", errors="replace").strip()
    if not value or "\n" in value:
        raise ValueError(f"invalid {field} metadata in {path}: {value!r}")
    return value


def read_package_arch(path: Path) -> str:
    """Return the Debian Architecture field for one .deb file."""
    return _read_deb_field(path, "Architecture")


def read_package_name(path: Path) -> str:
    """Return the Debian Package name field for one .deb file."""
    return _read_deb_field(path, "Package")


def _file_sha256(path: Path) -> str:
    """Compute the SHA256 hex digest of a regular file."""
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def stage_packages(
    artifacts: Path,
    arch: str,
    dest: Path,
    *,
    read_arch: Callable[[Path], str] = read_package_arch,
) -> list[Path]:
    """Copy .deb files applicable to arch into dest, returning sorted staged paths.

    For amd64, selects amd64 and all packages from deb-*-amd64 directories.
    For arm64, selects arm64 packages from deb-*-arm64 directories plus any
    Architecture: all packages from deb-*-amd64 directories in the same run.
    """
    if arch not in ARCHITECTURES:
        raise ValueError(f"unsupported target architecture: {arch}")
    if not artifacts.is_dir():
        raise ValueError(f"artifacts directory not found: {artifacts}")

    selected: dict[str, tuple[Path, str]] = {}
    for child in sorted(artifacts.iterdir()):
        if not child.is_dir():
            continue
        producer_arch = artifact_arch(child.name)
        for deb in sorted(child.rglob("*.deb")):
            pkg_arch = read_arch(deb)
            if producer_arch == "arm64" and pkg_arch == "all":
                raise ValueError(
                    f"{deb}: Architecture: all must be produced by amd64 only"
                )
            if pkg_arch not in (producer_arch, "all"):
                raise ValueError(
                    f"{deb}: unexpected Architecture {pkg_arch!r} in {child.name}"
                )
            include = (producer_arch == arch and pkg_arch in (arch, "all")) or (
                arch == "arm64" and producer_arch == "amd64" and pkg_arch == "all"
            )
            if not include:
                continue
            digest = _file_sha256(deb)
            existing = selected.get(deb.name)
            if existing is not None:
                if existing[1] != digest:
                    raise ValueError(
                        f"conflicting SHA256 for {deb.name}: {existing[0]} vs {deb}"
                    )
                continue
            selected[deb.name] = (deb, digest)

    if not selected:
        raise ValueError(f"no .deb packages found to install for {arch}")

    dest.mkdir(parents=True, exist_ok=True)
    staged: list[Path] = []
    for name in sorted(selected):
        source, _ = selected[name]
        target = dest / name
        shutil.copy2(source, target)
        staged.append(target)
    return staged


def wait_for_container(
    container: str,
    *,
    timeout: float = 120.0,
    interval: float = 2.0,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Wait until systemd inside the VyOS container finishes starting."""
    deadline = monotonic() + timeout
    last_state = "unknown"
    while True:
        inspect = run(
            ["docker", "inspect", "--format", "{{.State.Running}}", container],
            capture_output=True,
            text=True,
            check=False,
        )
        if inspect.returncode != 0 or inspect.stdout.strip() != "true":
            logs = run(
                ["docker", "logs", container],
                capture_output=True,
                text=True,
                check=False,
            )
            detail = (logs.stdout + logs.stderr).strip()
            raise RuntimeError(
                f"container {container!r} is not running"
                + (f":\n{detail}" if detail else "")
            )

        probe = run(
            ["docker", "exec", container, "systemctl", "is-system-running"],
            capture_output=True,
            text=True,
            check=False,
        )
        state = probe.stdout.strip()
        if state in READY_STATES:
            if state == "degraded":
                failed = run(
                    ["docker", "exec", container, "systemctl", "--failed", "--no-pager"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                print(
                    f"VyOS container booted in degraded state:\n{failed.stdout}",
                    file=sys.stderr,
                    flush=True,
                )
            return state
        if state:
            last_state = state
        if state not in BOOTING_STATES:
            raise RuntimeError(
                f"container {container!r} entered unexpected systemd state: {state!r}"
            )
        if monotonic() >= deadline:
            raise RuntimeError(
                f"timed out after {timeout:.0f}s waiting for container {container!r} "
                f"(last systemd state: {last_state!r})"
            )
        sleep(interval)


def query_installed_packages(
    container: str,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> frozenset[str]:
    """Return the set of Debian package names installed in the VyOS container."""
    result = run(
        [
            "docker",
            "exec",
            container,
            "dpkg-query",
            "-W",
            "-f=${Status}\\t${Package}\\n",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(
            f"dpkg-query failed in container {container!r} "
            f"with exit status {result.returncode}"
            + (f": {detail}" if detail else "")
        )
    installed: set[str] = set()
    for line in result.stdout.splitlines():
        status, sep, package = line.partition("\t")
        if sep and status == "install ok installed" and package:
            installed.add(package.split(":", 1)[0])
    if not installed:
        raise RuntimeError(
            f"dpkg-query reported no installed packages in container {container!r}"
        )
    return frozenset(installed)


def select_installed_debs(
    staged: Path,
    installed: frozenset[str],
    *,
    read_name: Callable[[Path], str] | None = None,
) -> tuple[list[str], list[str]]:
    """Filter staged .deb files to packages installed in the VyOS ISO.

    Also matches versioned linux-image-* packages (excluding -dbg) whenever the
    ISO already has a linux-image-* package installed, so kernel version bumps
    continue to be verified.
    """
    reader = read_package_name if read_name is None else read_name
    has_kernel_image = any(name.startswith("linux-image-") for name in installed)
    selected: list[str] = []
    skipped: list[str] = []
    for path in sorted(staged.iterdir()):
        if path.suffix != ".deb":
            continue
        pkg_name = reader(path)
        is_kernel_image = (
            has_kernel_image
            and pkg_name.startswith("linux-image-")
            and not pkg_name.endswith("-dbg")
        )
        if pkg_name in installed or is_kernel_image:
            selected.append(path.name)
        else:
            skipped.append(path.name)
    return selected, skipped


def disable_kdump_kernel_hook(
    container: str,
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> None:
    """Disable kdump-tools's kernel postinst hook inside the container.

    kdump-tools builds a secondary initramfs with MODULES=dep, which fails on a
    container's overlay rootfs because mkinitramfs cannot resolve a block
    device for '/'. Clearing the executable bit makes run-parts skip the hook
    while keeping linux-image-* and its primary initramfs generation intact.
    """
    result = run(
        [
            "docker",
            "exec",
            container,
            "sh",
            "-ec",
            f'if [ -e "{KDUMP_KERNEL_HOOK}" ]; then chmod -x "{KDUMP_KERNEL_HOOK}"; fi',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(
            f"failed to disable {KDUMP_KERNEL_HOOK} in container {container!r} "
            f"with exit status {result.returncode}"
            + (f": {detail}" if detail else "")
        )


def install_packages(
    container: str,
    container_dir: str,
    filenames: list[str],
    *,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> None:
    """Update APT metadata and install all selected .deb files inside the container."""
    if not filenames:
        raise ValueError("expected at least one staged .deb filename")
    base = container_dir.rstrip("/")
    deb_paths = [f"{base}/{name}" for name in sorted(filenames)]

    print(f"Updating APT package lists inside {container}...", flush=True)
    update = run(
        [
            "docker",
            "exec",
            "-e",
            "DEBIAN_FRONTEND=noninteractive",
            container,
            "apt-get",
            "update",
        ],
        check=False,
    )
    if update.returncode != 0:
        raise RuntimeError(
            f"apt-get update failed in container {container!r} "
            f"with exit status {update.returncode}"
        )

    print(
        f"Installing {len(deb_paths)} package(s) inside {container}...",
        flush=True,
    )
    install = run(
        [
            "docker",
            "exec",
            "-e",
            "DEBIAN_FRONTEND=noninteractive",
            container,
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
            *deb_paths,
        ],
        check=False,
    )
    if install.returncode != 0:
        raise RuntimeError(
            f"package installation failed in container {container!r} "
            f"with exit status {install.returncode}"
        )


def positive_seconds(value: str) -> float:
    """Argparse type requiring a finite positive timeout in seconds."""
    seconds = float(value)
    if not 0 < seconds < float("inf"):
        raise argparse.ArgumentTypeError("timeout must be finite and positive")
    return seconds


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for staging and installing verification packages."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    stage = subparsers.add_parser("stage", help="Stage .deb files for one architecture")
    stage.add_argument("--artifacts", type=Path, required=True)
    stage.add_argument("--arch", choices=ARCHITECTURES, required=True)
    stage.add_argument("--dest", type=Path, required=True)

    install = subparsers.add_parser(
        "install", help="Wait for VyOS container boot and install staged .deb files"
    )
    install.add_argument("--container", default="vyos")
    install.add_argument("--container-dir", default="/tmp/verify-debs")
    install.add_argument("--staged", type=Path, required=True)
    install.add_argument("--boot-timeout", type=positive_seconds, default=120.0)

    args = parser.parse_args(argv)
    try:
        if args.command == "stage":
            staged = stage_packages(args.artifacts, args.arch, args.dest)
            print(
                f"Staged {len(staged)} .deb package(s) for {args.arch} in {args.dest}",
                file=sys.stderr,
            )
        else:
            if not args.staged.is_dir():
                raise ValueError(f"staged directory not found: {args.staged}")
            staged_debs = [
                path for path in args.staged.iterdir() if path.suffix == ".deb"
            ]
            if not staged_debs:
                raise ValueError(f"no staged .deb files in {args.staged}")
            state = wait_for_container(args.container, timeout=args.boot_timeout)
            print(
                f"VyOS container {args.container!r} ready (systemd state: {state})",
                flush=True,
            )
            installed = query_installed_packages(args.container)
            selected, skipped = select_installed_debs(args.staged, installed)
            print(
                f"Selected {len(selected)} of {len(staged_debs)} staged package(s) "
                f"installed in the VyOS ISO (skipped {len(skipped)})",
                flush=True,
            )
            if not selected:
                print(
                    "No staged packages are installed in the VyOS ISO; "
                    "skipping container installation.",
                    flush=True,
                )
                return 0
            disable_kdump_kernel_hook(args.container)
            install_packages(args.container, args.container_dir, selected)
    except (OSError, ValueError, RuntimeError) as error:
        return cli_error("verify_vyos_install", error)
    return 0


if __name__ == "__main__":
    sys.exit(main())
