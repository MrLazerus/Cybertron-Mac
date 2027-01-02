"""The Node tests leave out one known warning and nothing else."""

import shutil
import subprocess
import unittest

from node_support import NODE_FILTER


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class NodeWarningTests(unittest.TestCase):
    def run_node(self, source):
        return subprocess.run([shutil.which("node"), *NODE_FILTER, "--input-type=module", "-", "argument"],
                              input=source, capture_output=True, text=True, timeout=60)

    def test_only_the_local_storage_warning_is_left_out(self):
        proc = self.run_node(
            "globalThis.localStorage;"
            "process.emitWarning('localStorage is not available because --localstorage-file was not provided.',"
            " 'ExperimentalWarning');"
            "console.log(process.argv[2]);")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(proc.stdout.strip(), "argument")

    def test_other_warnings_and_errors_are_still_printed(self):
        proc = self.run_node(
            "globalThis.localStorage;"
            "process.emitWarning('another experimental warning', 'ExperimentalWarning');"
            "process.emitWarning('localStorage is not available because --localstorage-file was not provided.',"
            " 'Warning');"
            "console.error('real error written to stderr');"
            "setTimeout(() => { throw new Error('real exception'); }, 0);")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("ExperimentalWarning: another experimental warning", proc.stderr)
        self.assertIn("Warning: localStorage is not available because --localstorage-file was not provided.", proc.stderr)
        self.assertIn("real error written to stderr", proc.stderr)
        self.assertIn("Error: real exception", proc.stderr)


if __name__ == "__main__":
    unittest.main()
