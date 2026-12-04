"""The TUI plugin under Node against a scripted opencode host (plugin_harness.mjs).

Node runs the plugin's TypeScript by stripping the types (Node 22.18 and
later do it by default), so the plugin is copied to a .mts file first: Node
strips .ts and .mts files but not .tsx. The test is skipped when no such Node
is on PATH.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.join(HERE, "..", "plugin", "basalt-ahead.tsx")
HARNESS = os.path.join(HERE, "plugin_harness.mjs")


def node_with_types() -> str | None:
    """A node executable that runs TypeScript by stripping types, or None."""
    node = shutil.which("node")
    if node is None:
        return None
    try:
        out = subprocess.run([node, "-e", "process.stdout.write(String(!!(process.features && process.features.typescript)))"],
                             capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return node if out.stdout.strip() == b"true" else None


class PluginTest(unittest.TestCase):

    def test_plugin_in_a_scripted_host(self):
        node = node_with_types()
        if node is None:
            self.skipTest("needs a node that strips TypeScript types (22.18 or later)")
        with tempfile.TemporaryDirectory() as tmp:
            copy = os.path.join(tmp, "basalt-ahead.mts")
            shutil.copyfile(PLUGIN, copy)
            proc = subprocess.run([node, HARNESS, copy], capture_output=True, timeout=60)
        # The harness prints ASCII only; anything else is shown escaped.
        out = proc.stdout.decode("utf-8", "backslashreplace") + proc.stderr.decode("utf-8", "backslashreplace")
        self.assertEqual(proc.returncode, 0, out)
        self.assertNotIn("FAIL", out, out)
        self.assertIn("the draft holds the pasted text exactly as submit sends it", out)


if __name__ == "__main__":
    unittest.main()
