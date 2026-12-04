"""Contracts shared by the manual and publication workflows (stdlib only)."""

import json
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
WORKFLOWS = ROOT / ".github/workflows"
ACTIONS = ROOT / ".github/actions"
JOB_PATTERN = re.compile(r"^  ([A-Za-z0-9_-]+):$")


def job_text(workflow: str, job: str) -> str:
    """Extract one job for workflow contract tests, independently of cache policy."""
    lines = workflow.splitlines()
    start = None
    for index, line in enumerate(lines):
        match = JOB_PATTERN.fullmatch(line)
        if match is None:
            continue
        if start is None:
            if match[1] == job:
                start = index
        else:
            return "\n".join(lines[start:index]) + "\n"
    if start is None:
        raise ValueError(f"workflow job not found: {job}")
    return "\n".join(lines[start:]) + "\n"


class TestWorkflowTests(unittest.TestCase):
    """Workflow and action contracts shared by manual and publication runs."""

    def test_job_text_boundaries_and_missing_jobs(self):
        """The workflow helper includes the complete first and final job blocks."""
        workflow = "jobs:\n  build:\n    steps: []\n  verify:\n    steps: []\n"
        self.assertEqual(job_text(workflow, "build"), "  build:\n    steps: []\n")
        self.assertEqual(job_text(workflow, "verify"), "  verify:\n    steps: []\n")
        with self.assertRaisesRegex(ValueError, "workflow job not found"):
            job_text(workflow, "publish")

    def test_publish_recipe_sources_are_pinned_before_compilation(self):
        """Only planned source descriptors enable exact recipe checkout pinning."""
        text = (WORKFLOWS / "build-recipe.yaml").read_text()
        self.assertIn(
            "steps.cache.outputs.cache-hit != 'true' && matrix.source != null", text
        )
        self.assertIn(
            "SOURCE_REVISIONS: ${{ toJSON(matrix.source.repositories) }}", text
        )
        self.assertIn(
            "PACKAGE_SOURCE_REVISIONS: ${{ toJSON(matrix.source.repositories || null) }}",
            text,
        )
        self.assertIn('--sources "$SOURCE_REVISIONS"', text)
        self.assertIn('export PYTHONPATH="$GITHUB_WORKSPACE/workflow/scripts', text)
        self.assertLess(
            text.index("prepare_package_build.py"), text.index("package_sources.py pin")
        )
        self.assertLess(
            text.index("package_sources.py pin"), text.index("python3 build.py")
        )

    def test_unpinned_recipe_builds_also_retry_sources(self):
        """Manual Test gets retry support without source pinning or caches."""
        text = (WORKFLOWS / "build-recipe.yaml").read_text()
        self.assertIn(
            "steps.cache.outputs.cache-hit != 'true' && matrix.source == null", text
        )
        self.assertLess(
            text.index("prepare_package_build.py"),
            text.index("package_sources.py retry-clones"),
        )
        self.assertLess(
            text.index("package_sources.py retry-clones"),
            text.index("python3 build.py"),
        )

    def test_restore_requires_exact_hit_and_cleans_up_without_saving(self):
        """Restore preserves compression/paths, uploads only on exact hits, and never saves."""
        text = (ACTIONS / "restore-package/action.yaml").read_text()
        self.assertIn("steps.restore.outputs.cache-hit == 'true'", text)
        self.assertNotIn("actions/cache/save@", text)
        self.assertNotIn("save_cache_key", text)
        self.assertEqual(text.count("path: ${{ steps.paths.outputs.cache }}"), 1)
        self.assertLess(
            text.index("name: Check and upload package artifacts"),
            text.index("name: Clean up restored package files"),
        )
        self.assertNotIn("restore-keys:", text)

    def test_callers_share_build_implementations_and_choose_cache_policy(self):
        """Test and publish call reusable builds with different cache policy."""
        for caller, cached in (("test", "false"), ("publish", "true")):
            workflow = (WORKFLOWS / f"{caller}.yaml").read_text()
            for job, reusable in (("build", "recipe"), ("build-extra", "standalone")):
                with self.subTest(caller=caller, job=job):
                    text = job_text(workflow, job)
                    self.assertIn(
                        f"uses: ./.github/workflows/build-{reusable}.yaml", text
                    )
                    self.assertIn(f"cache: {cached}", text)
                    self.assertIn("image:", text)
                    self.assertIn("build-ref:", text)
                    self.assertNotIn("steps:", text)

    def test_reusable_build_calls_map_only_app_secrets(self):
        """Recipe builds receive App credentials explicitly; standalone none."""
        for caller in ("test", "publish"):
            workflow = (WORKFLOWS / f"{caller}.yaml").read_text()
            with self.subTest(caller=caller):
                build = job_text(workflow, "build")
                self.assertIn("APP_CLIENT_ID: ${{ secrets.APP_CLIENT_ID }}", build)
                self.assertIn("APP_PRIVATE_KEY: ${{ secrets.APP_PRIVATE_KEY }}", build)
                self.assertNotIn("secrets: inherit", build)
                self.assertNotIn("secrets:", job_text(workflow, "build-extra"))

    def test_planners_receive_raw_inputs_and_publication_context(self):
        """Planners receive raw inputs plus publication context."""
        test = job_text((WORKFLOWS / "test.yaml").read_text(), "setup-matrix")
        for env, name in (
            ("PACKAGES", "package"),
            ("EXTRA_PACKAGES", "package-extra"),
            ("DEPS", "deps"),
        ):
            self.assertIn(f"{env}: ${{{{ inputs.{name} }}}}", test)
        self.assertIn(
            'plan_builds.py test --packages "$PACKAGES" --extra-packages "$EXTRA_PACKAGES" --deps "$DEPS"',
            test,
        )
        self.assertNotIn("jq", test)
        publish = job_text((WORKFLOWS / "publish.yaml").read_text(), "cache-check")
        self.assertIn("working-directory: patch", publish)
        self.assertIn("plan_builds.py publish", publish)
        for flag in (
            "--patch-root",
            "--workflow-root",
            "--image",
            "--repository-commit",
            "--repository",
            "--ref",
            "--run",
        ):
            self.assertIn(flag, publish)
        self.assertIn("force+=(--force-rebuild)", publish)
        self.assertIn('"${force[@]}" >> "$GITHUB_OUTPUT"', publish)
        self.assertIn("workflow/input-manifest.json", publish)

    def test_native_builds_apply_policy_before_execution(self):
        """Reusable build workflows order policy steps before the build."""
        for name in ("recipe", "standalone"):
            text = (WORKFLOWS / f"build-{name}.yaml").read_text()
            self.assertIn("runs-on: ${{ matrix.runner_label }}", text)
            self.assertIn("image: ${{ inputs.image }}", text)
            self.assertIn("if: ${{ inputs.cache }}", text)
            self.assertIn("steps.cache.outputs.cache-hit != 'true'", text)
            self.assertIn("path: ${{ steps.paths.outputs.cache }}", text)
            self.assertIn("uses: ./workflow/.github/actions/package-artifacts", text)
            build = (
                "python3 build.py" if name == "recipe" else "dpkg-buildpackage --build="
            )
            self.assertLess(text.index("prepare_package_build.py"), text.index(build))
            if name == "recipe":
                self.assertLess(
                    text.index("git apply --3way"),
                    text.index("prepare_package_build.py"),
                )
                self.assertIn("go-version:", text)
                self.assertIn("Pin-Priority: 1001", text)
                self.assertIn(
                    "cache: false", text
                )  # No implicit setup-go cache in Test.
            else:
                self.assertIn("then build_type=any", text)
                self.assertIn("--group build-extra --root packages", text)
                self.assertIn("matrix.commit || inputs.build-ref", text)

    def test_untrusted_checkouts_do_not_persist_credentials(self):
        """Untrusted-source checkouts stop persisting git credentials."""
        recipe = (WORKFLOWS / "build-recipe.yaml").read_text()
        self.assertIn("repository: techbymatt/tbm-vyos-patch", recipe)
        self.assertIn("persist-credentials: false", recipe)
        standalone = (WORKFLOWS / "build-standalone.yaml").read_text()
        self.assertIn("repository: vyos/${{ matrix.package }}", standalone)
        self.assertIn("persist-credentials: false", standalone)
        publish = job_text((WORKFLOWS / "publish.yaml").read_text(), "cache-check")
        self.assertIn("persist-credentials: false", publish)

    def test_tool_and_source_checkouts_never_leave_git_tokens_for_build_scripts(self):
        """Source compilation cannot read persisted credentials from the tools checkout."""
        for path in WORKFLOWS.glob("*.yaml"):
            text = path.read_text()
            # Extract action blocks directly, including steps with no name/id.
            checkouts = re.findall(
                r"uses: actions/checkout@[^\n]*\n(.*?)(?=\n      -|\n    (?:strategy|timeout-minutes):|\Z)",
                text,
                re.DOTALL,
            )
            self.assertTrue(checkouts, path.name)
            for checkout in checkouts:
                with self.subTest(workflow=path.name):
                    self.assertIn("persist-credentials: false", checkout)

    def test_build_probe_keeps_inventory_and_checkout_credentials_scoped(self):
        """Only the owner can read the patch repo; a checkout failure does not skip probing."""
        workflow = (WORKFLOWS / "probe-build-network.yaml").read_text()
        inventory = job_text(workflow, "inventory")
        probe = job_text(workflow, "probe")
        for job in (inventory, probe):
            self.assertIn("github.repository == 'techbymatt/vyos-pkg'", job)
            self.assertIn("head.repo.full_name == github.repository", job)
            self.assertIn("repositories: tbm-vyos-patch", job)
            self.assertIn("permission-contents: read", job)
        self.assertIn("targets: ${{ steps.targets.outputs.targets }}", inventory)
        self.assertIn("needs: inventory", probe)
        self.assertIn("if: ${{ !cancelled()", probe)
        self.assertIn("needs.inventory.outputs.targets || '[]'", probe)
        self.assertIn("bash scripts/probe_build_network.sh", probe)
        public, private = probe.split(
            "- name: Probe authenticated patch repository access"
        )
        self.assertNotIn("PATCH_TOKEN", public)
        self.assertIn("PATCH_TOKEN: ${{ steps.app-token.outputs.token }}", private)

    def test_build_probe_accepts_caller_inputs_and_named_secrets(self):
        """Publish can pin the probe while manual and PR entry points remain usable."""
        workflow = (WORKFLOWS / "probe-build-network.yaml").read_text()
        self.assertIn("  workflow_dispatch:", workflow)
        self.assertIn("  pull_request:", workflow)
        call = workflow.split("  workflow_call:\n", 1)[1].split("  #", 1)[0]
        self.assertIn("      image:", call)
        self.assertIn("      build-ref:", call)
        self.assertIn(
            "    secrets:\n      APP_CLIENT_ID:\n        required: true", call
        )
        self.assertIn("      APP_PRIVATE_KEY:\n        required: true", call)
        self.assertIn("ref: ${{ inputs.build-ref }}", job_text(workflow, "inventory"))
        probe = job_text(workflow, "probe")
        self.assertIn(
            "image: ${{ inputs.image || 'ghcr.io/techbymatt/vyos-build:rolling' }}",
            probe,
        )

    def test_build_probe_ipv6_is_manual_opt_in(self):
        workflow = (WORKFLOWS / "probe-build-network.yaml").read_text()
        dispatch, call = workflow.split("  workflow_call:\n", 1)
        self.assertRegex(
            dispatch,
            r"      probe-ipv6:\n        description: [^\n]+\n"
            r"        default: false\n        type: boolean\n",
        )
        self.assertNotIn("probe-ipv6:", call)
        self.assertIn(
            "    env:\n      PROBE_IPV6: ${{ github.event_name == 'workflow_dispatch'"
            " && inputs.probe-ipv6 && 'true' || 'false' }}",
            job_text(workflow, "probe"),
        )

    def test_publish_waits_for_the_pages_artifact_before_deploying(self):
        """Artifact listings lag finalisation, so publish polls before deploying."""
        publish = job_text((WORKFLOWS / "publish.yaml").read_text(), "publish")
        self.assertIn("actions: read", publish)
        upload = publish.index("uses: actions/upload-pages-artifact@")
        wait = publish.index("name: Wait for the Pages artifact to be listed")
        deploy = publish.index("uses: actions/deploy-pages@")
        self.assertLess(upload, wait)
        self.assertLess(wait, deploy)
        self.assertIn("GH_TOKEN: ${{ github.token }}", publish)
        self.assertIn(
            "actions/runs/${GITHUB_RUN_ID}/artifacts?name=github-pages", publish
        )

    def test_publish_calls_one_non_gating_network_probe(self):
        """Diagnostics skip no-op runs but still run after a failed cache check."""
        workflow = (WORKFLOWS / "publish.yaml").read_text()
        probe = job_text(workflow, "probe-network")
        uses = "uses: ./.github/workflows/probe-build-network.yaml"
        self.assertEqual(workflow.count(uses), 1)
        self.assertIn(uses, probe)
        self.assertIn("needs: [cache-check]", probe)
        self.assertIn("if: ${{ !cancelled()", probe)
        self.assertIn("needs.cache-check.outputs.changed == 'true'", probe)
        self.assertIn("needs.cache-check.result == 'failure'", probe)
        self.assertIn("build-ref: ${{ needs.cache-check.outputs.patch-commit }}", probe)
        self.assertIn(
            "image: ${{ needs.cache-check.outputs.image || 'ghcr.io/techbymatt/vyos-build:rolling' }}",
            probe,
        )
        for permission in ("actions", "contents", "packages"):
            self.assertIn(f"{permission}: read", probe)
        for secret in ("APP_CLIENT_ID", "APP_PRIVATE_KEY"):
            self.assertIn(f"{secret}: ${{{{ secrets.{secret} }}}}", probe)
        self.assertNotIn("secrets: inherit", probe)
        self.assertNotIn("steps:", probe)
        cache = job_text(workflow, "cache-check")
        self.assertIn(
            "patch-commit: ${{ steps.plan.outputs.patch-commit || steps.checkout.outputs.commit }}",
            cache,
        )
        for job in ("build", "build-extra", "restore-cached", "verify", "publish"):
            with self.subTest(job=job):
                self.assertNotIn("probe-network", job_text(workflow, job))

    def test_build_probe_reports_placement_from_the_probe_attempt(self):
        """Pagination and prefixed names work; only setup logs establish placement."""
        workflow = (WORKFLOWS / "probe-build-network.yaml").read_text()
        script = textwrap.dedent(
            job_text(workflow, "placement").split("run: |\n", 1)[1]
        )
        self.assertIn("gh api --paginate \\\n", script)
        self.assertNotRegex(script, r"gh api[^\n]*--slurp")
        query = re.search(r"--jq '([^']+)'", script)[1]
        self.assertTrue(query.startswith(".jobs[] |"))
        name_filter = json.loads(re.search(r'test\((".*?")\)', query)[1])
        for name in ("Probe (amd64)", "Network diagnostics / Probe (arm64)"):
            self.assertRegex(name, name_filter)
        for name in ("Build (amd64)", "Probe (arm64) / unrelated", "Not Probe (amd64)"):
            self.assertNotRegex(name, name_filter)
        fixture = r"""timeout() { shift; "$@"; }
gh() {
  if [[ " $* " == *' --slurp '* && " $* " == *' --jq '* ]]; then
    echo 'the --slurp option is not supported with --jq' >&2
    return 1
  fi
  case "$*" in
    *'/runs/42/attempts/2/jobs?per_page=100'*)
      printf '11\t%sProbe (amd64)\thttps://example.org/jobs/11\n' "$PROBE_JOB_PREFIX"
      printf '12\t%sProbe (arm64)\thttps://example.org/jobs/12\n' "$PROBE_JOB_PREFIX" ;;
    *'/jobs/11/logs')
      printf '2026-11-19T00:00:00Z %s\r\n' \
        '##[group]Runner Image Provisioner' 'Region: us-east-1' 'Cloud: AWS' \
        '##[endgroup]' 'Cloud: ignored' ;;
    *'/jobs/12/logs') return 1 ;;
    *) return 99 ;;
  esac
}
"""
        with tempfile.TemporaryDirectory() as temporary:
            for index, prefix in enumerate(("", "Network diagnostics / ")):
                with self.subTest(prefix=prefix):
                    summary = Path(temporary) / f"summary-{index}"
                    subprocess.run(
                        ["bash", "-e", "-o", "pipefail", "-c", fixture + script],
                        env={
                            **os.environ,
                            "GITHUB_REPOSITORY": "example/repo",
                            "GITHUB_RUN_ID": "42",
                            "GITHUB_RUN_ATTEMPT": "2",
                            "GITHUB_STEP_SUMMARY": str(summary),
                            "PROBE_JOB_PREFIX": prefix,
                        },
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    report = summary.read_text()
                    self.assertIn(
                        f"| [{prefix}Probe (amd64)](https://example.org/jobs/11) | AWS | us-east-1 |",
                        report,
                    )
                    self.assertIn(
                        f"| [{prefix}Probe (arm64)](https://example.org/jobs/12) | unavailable | unavailable |",
                        report,
                    )

    def test_shared_output_policy_precedes_both_uploads(self):
        """Artifact uploads run after the output policy check."""
        text = (ACTIONS / "package-artifacts/action.yaml").read_text()
        check = text.index("package_build_policy.py check")
        self.assertLess(check, text.index("name: Upload the .deb"))
        self.assertLess(check, text.index("name: Upload the remaining"))
        self.assertIn("if-no-files-found: error", text)
        self.assertIn("path: ${{ steps.paths.outputs.debs }}", text)
        self.assertIn("path: ${{ steps.paths.outputs.sources }}", text)
        restore = (ACTIONS / "restore-package/action.yaml").read_text()
        self.assertIn("uses: ./workflow/.github/actions/package-artifacts", restore)
        self.assertIn("path: ${{ steps.paths.outputs.cache }}", restore)
        self.assertIn('package_layout.py" clean', restore)
        self.assertIn(
            "uses: ./workflow/.github/actions/package-cache-compression", restore
        )
        self.assertNotIn("fail-on-cache-miss", restore)
        self.assertIn("id: restore\n", restore)
        self.assertIn("steps.restore.outputs.cache-hit == 'true'", restore)

    def test_path_contract_matches_legacy_cache_order(self):
        """package-paths emits the legacy cache order for each group."""
        text = (ACTIONS / "package-paths/action.yaml").read_text()
        script = textwrap.dedent(text.split("      run: |\n", 1)[1])
        for group in ("build", "build-extra"):
            with self.subTest(group=group), tempfile.TemporaryDirectory() as temporary:
                output = Path(temporary) / "output"
                subprocess.run(
                    ["bash", "-eu", "-c", script],
                    check=True,
                    env={
                        **os.environ,
                        "GROUP": group,
                        "PACKAGE": "linux-kernel",
                        "GITHUB_OUTPUT": str(output),
                        "GITHUB_ACTION_PATH": str(ACTIONS / "package-paths"),
                    },
                )
                result = output.read_text()
                directory = (
                    "vyos-build/scripts/package-build/linux-kernel"
                    if group == "build"
                    else "packages"
                )
                metadata = (
                    "vyos-build/scripts/package-build/**"
                    if group == "build"
                    else "packages"
                )
                sources = "\n".join(
                    f"{metadata}/{suffix}"
                    for suffix in (
                        "*.buildinfo",
                        "*.changes",
                        "*.dsc",
                        "*debian.tar.*",
                        "*orig.tar.*",
                    )
                )
                self.assertIn(
                    f"cache<<PATHS\n{directory}/*.deb\n{sources}\nPATHS", result
                )

    def test_restore_keeps_eight_native_slots(self):
        """Restore jobs keep all eight native matrix slots."""
        text = job_text((WORKFLOWS / "publish.yaml").read_text(), "restore-cached")
        self.assertIn("runs-on: ${{ matrix.runner_label }}", text)
        for slot in range(8):
            self.assertIn(f"entry: ${{{{ toJSON(matrix.entries[{slot}]) }}}}", text)
        self.assertEqual(
            text.count("uses: ./workflow/.github/actions/restore-package"), 8
        )

    def test_restore_slots_match_planner_batch_size(self):
        """Publish restore slots stay in sync with the planner batch size."""
        try:
            from .build_matrix import RESTORE_BATCH_SIZE
        except ImportError:
            from build_matrix import RESTORE_BATCH_SIZE
        slots = sorted(
            {
                int(match)
                for match in re.findall(
                    r"toJSON\(matrix\.entries\[(\d+)\]\)",
                    (WORKFLOWS / "publish.yaml").read_text(),
                )
            }
        )
        self.assertEqual(slots, list(range(RESTORE_BATCH_SIZE)))

    def test_combined_verification_preserves_producer_directories(self):
        """Verification downloads keep producer directories intact."""
        for name in ("test", "publish"):
            text = job_text((WORKFLOWS / f"{name}.yaml").read_text(), "verify")
            self.assertIn("uses: ./.github/workflows/verify-packages.yaml", text)
            self.assertIn("!contains(needs.*.result, 'failure')", text)
            if name == "test":
                self.assertIn(
                    "architectures: ${{ needs.setup-matrix.outputs.verify-arches }}",
                    text,
                )
                self.assertIn(
                    "expected-artifacts: ${{ needs.setup-matrix.outputs.verify-plan }}",
                    text,
                )
            else:
                self.assertIn(
                    "architectures: ${{ needs.cache-check.outputs.verify-arches }}",
                    text,
                )
                self.assertIn(
                    "expected-artifacts: ${{ needs.cache-check.outputs.verify-plan }}",
                    text,
                )
                self.assertIn("needs.cache-check.outputs.changed == 'true'", text)
                self.assertIn(
                    "(needs.build.result == 'success'"
                    " || needs.build-extra.result == 'success'"
                    " || needs.restore-cached.result == 'success')",
                    text,
                )
        verify = (WORKFLOWS / "verify-packages.yaml").read_text()
        validate = job_text(verify, "validate")
        install = job_text(verify, "install")
        self.assertIn("runs-on: ubuntu-26.04", validate)
        self.assertNotIn("container:", validate)
        self.assertNotIn("matrix:", validate)
        self.assertIn("pattern: deb-*\n", validate)
        self.assertIn("merge-multiple: false", validate)
        self.assertIn("EXPECTED_ARTIFACTS: ${{ inputs.expected-artifacts }}", validate)
        self.assertIn(
            '--artifacts packages --expected-arches "$EXPECTED_ARCHES" --expected-artifacts "$EXPECTED_ARTIFACTS"',
            validate,
        )
        self.assertIn("needs: validate", install)
        self.assertIn(
            "runs-on: ${{ matrix.arch == 'arm64' && 'ubuntu-26.04-arm' || 'ubuntu-26.04' }}",
            install,
        )
        self.assertIn("arch: ${{ fromJSON(inputs.architectures) }}", install)
        self.assertIn("repository: vyos/vyos-build", install)
        self.assertIn("sparse-checkout: scripts/iso-to-oci", install)
        self.assertIn("--repo techbymatt/tbm-vyos", install)
        self.assertIn("scripts/iso-to-oci", install)
        self.assertIn("docker import", install)
        self.assertIn("docker network create", install)
        self.assertIn("--ipv6", install)
        self.assertIn("docker run -d --rm", install)
        self.assertIn("--privileged", install)
        self.assertIn("-v /lib/modules:/lib/modules", install)
        self.assertIn("scripts/verify_vyos_install.py stage", install)
        self.assertIn("scripts/verify_vyos_install.py install", install)
        self.assertIn("if: ${{ always() }}", install)
        self.assertNotIn("continue-on-error: true", verify)
        self.assertNotIn("lintian", verify)

    def test_package_settings_drive_toolchain_timeouts_and_cache_setup_order(self):
        """Only requested Go builds install Go; cache hits skip preparation entirely."""
        recipe = (WORKFLOWS / "build-recipe.yaml").read_text()
        self.assertIn("steps.cache.outputs.cache-hit != 'true' && matrix.go", recipe)
        self.assertIn("timeout-minutes: ${{ matrix.timeout_minutes || 150 }}", recipe)
        for step in ("Patch vyos-build", "Apply package build policy", "Setup golang"):
            self.assertLess(
                recipe.index("name: Cache build"), recipe.index("name: " + step)
            )
        for name in ("recipe", "standalone"):
            text = (WORKFLOWS / f"build-{name}.yaml").read_text()
            self.assertIn(
                "uses: ./workflow/.github/actions/package-cache-compression", text
            )
            self.assertLess(
                text.index("package-cache-compression"), text.index("name: Cache build")
            )
            self.assertIn("max-parallel: ${{ inputs.max-parallel }}", text)
        standalone = (WORKFLOWS / "build-standalone.yaml").read_text()
        self.assertEqual(standalone.count("sudo apt-get update"), 1)
        self.assertIn(
            "timeout-minutes: ${{ matrix.timeout_minutes || 30 }}", standalone
        )

    def test_gzip_shim_is_shared_once_per_runner(self):
        """Eight restore slots and fresh builds reuse one gzip cache shim."""
        text = (ACTIONS / "package-cache-compression/action.yaml").read_text()
        script = textwrap.dedent(text.split("      run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "path"
            env = {**os.environ, "RUNNER_TEMP": str(root), "GITHUB_PATH": str(output)}
            for _ in range(2):
                subprocess.run(["bash", "-eu", "-c", script], env=env, check=True)
            shim = root / "package-cache-gzip"
            self.assertEqual(output.read_text(), str(shim) + "\n")
            self.assertEqual(
                subprocess.run([str(shim / "zstd")], check=False).returncode, 1
            )

    def test_planned_verification_outputs_are_declared(self):
        """Both callers expose every planner output consumed by Verify."""
        for name, job in (("test", "setup-matrix"), ("publish", "cache-check")):
            text = job_text((WORKFLOWS / f"{name}.yaml").read_text(), job)
            for output in ("verify-arches", "verify-plan"):
                self.assertIn(f"{output}: ${{{{ steps.plan.outputs.{output} }}}}", text)

    def test_fast_tool_checks_require_no_build_container_or_secrets(self):
        """PR checks exercise Debian fixtures without compiling upstream packages."""
        text = (WORKFLOWS / "check.yaml").read_text()
        self.assertIn("pull_request:", text)
        self.assertIn("cancel-in-progress: true", text)
        self.assertIn("python3 -m unittest discover -s scripts -v", text)
        self.assertIn("persist-credentials: false", text)
        self.assertNotIn("container:", text)
        self.assertNotIn("secrets.", text)

    def test_publish_jobs_are_repository_gated(self):
        """Every publish job refuses to run outside the canonical repository."""
        workflow = (WORKFLOWS / "publish.yaml").read_text()
        for job in (
            "cache-check",
            "probe-network",
            "build",
            "build-extra",
            "restore-cached",
            "verify",
            "publish",
        ):
            with self.subTest(job=job):
                self.assertIn(
                    "github.repository == 'techbymatt/vyos-pkg'",
                    job_text(workflow, job),
                )

    def test_publication_requires_rolling_branch(self):
        """Only the rolling branch can publish; tags and other branches do not match."""
        text = job_text((WORKFLOWS / "publish.yaml").read_text(), "publish")
        self.assertIn(
            "    if: ${{ !cancelled()"
            " && github.repository == 'techbymatt/vyos-pkg'"
            " && github.ref == 'refs/heads/rolling'"
            " && needs.verify.result == 'success' }}\n",
            text,
        )

    def test_publication_requires_successful_verification(self):
        """Publish gates on a successful verify job."""
        text = job_text((WORKFLOWS / "publish.yaml").read_text(), "publish")
        self.assertIn("needs.verify.result == 'success'", text)
        self.assertIn("      - verify\n", text)
        self.assertIn("_site/input-manifest.json", text)


if __name__ == "__main__":
    unittest.main()
