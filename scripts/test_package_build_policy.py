"""Fresh and restored package output ownership checks."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from . import package_build_policy as policy
except ImportError:
    import package_build_policy as policy


class PolicyTests(unittest.TestCase):
    """Tests for output policy checks."""

    def test_output_policy_uses_control_metadata_not_filename(self) -> None:
        """Output checks trust dpkg metadata and reject misleading filenames."""
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "misleading_arm64.deb").write_bytes(b"fixture")
            with patch.object(policy.subprocess, "check_output", return_value="all\n"):
                policy.check_outputs("build", "net-snmp", "amd64", directory)
                with self.assertRaisesRegex(ValueError, "Architecture"):
                    policy.check_outputs("build", "net-snmp", "arm64", directory)
                with self.assertRaisesRegex(ValueError, "no arm64 build"):
                    policy.check_outputs("build", "pyhumps", "arm64", directory)
            with (
                patch.object(policy.subprocess, "check_output", return_value="amd64\n"),
                self.assertRaisesRegex(ValueError, "expected.*all"),
            ):
                policy.check_outputs("build", "pyhumps", "amd64", directory)
            with (
                patch.object(
                    policy.subprocess,
                    "check_output",
                    side_effect=subprocess.CalledProcessError(2, "dpkg-deb"),
                ),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                policy.check_outputs("build", "net-snmp", "amd64", directory)

    def test_empty_outputs_fail(self) -> None:
        """Directories without .deb outputs are rejected."""
        with (
            tempfile.TemporaryDirectory() as temporary,
            self.assertRaisesRegex(ValueError, "no .deb outputs"),
        ):
            policy.check_outputs("build", "net-snmp", "arm64", Path(temporary))


if __name__ == "__main__":
    unittest.main()
