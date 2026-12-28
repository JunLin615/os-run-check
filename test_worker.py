"""Offline worker compatibility checks. No processes, network or services."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
import sys
import unittest
from unittest.mock import Mock, patch

from worker import Capabilities, FakeWorker, Submission, WorkerResult, foreground, negotiate


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.argv = ["tool", "--", "--child-flag", "two words"]
        self.request = Submission("job", "try-1")
        self.result = WorkerResult("job", "try-1", "completed", 75, True)
        self.node = FakeWorker(Capabilities("a"), self.result)

    def dispatch(self, node, request=None):
        return foreground(
            self.argv, self.fail, backend="worker", worker=node, request=request or self.request
        )

    def test_local_default_preserves_foreground(self):
        cwd = os.getcwd()

        def local(args):
            self.assertIs(args, self.argv)
            self.assertEqual(os.getcwd(), cwd)
            print(sys.stdin.read(), end="")
            print("diagnostic", file=sys.stderr)
            return 17

        output, err = StringIO(), StringIO()
        with patch("sys.stdin", StringIO("hello")), redirect_stdout(output), redirect_stderr(err):
            code = foreground(self.argv, local, worker=self.node, request=self.request)
        self.assertEqual((code, output.getvalue(), err.getvalue()), (17, "hello", "diagnostic\n"))
        self.assertEqual(self.node.history, [])
        with self.assertRaises(KeyboardInterrupt):
            foreground(self.argv, Mock(side_effect=KeyboardInterrupt))

    def test_unconfigured_or_incompatible_never_dispatches(self):
        for name in ("", "typo", "worker"):
            with self.assertRaises(ValueError):
                foreground(self.argv, self.fail, backend=name)
        self.assertEqual(negotiate(Capabilities("a", versions=(2, 1)), versions=(1, 2)), 1)
        for caps in (
            Capabilities("a", versions=(2,)),
            Capabilities("a", controllers=("cpu", "memory")),
            Capabilities("a", runtimes=("other",)),
            Capabilities("a", workspaces=("snapshot",)),
        ):
            node = FakeWorker(caps, self.result)
            with self.assertRaises(ValueError):
                self.dispatch(node)
            self.assertEqual(node.history, [])
        with self.assertRaises(ValueError):
            self.dispatch(self.node, Submission("job", "try-1", version=2))
        self.assertEqual(self.node.history, [])

    def test_result_75_is_ambiguous_only_on_the_exit_channel(self):
        self.assertEqual(self.dispatch(self.node), 75)
        self.assertEqual(self.node.history, ["submitted", "accepted", "running", "completed"])
        deferred = WorkerResult("job", "try-1", "deferred", 75, False)
        busy = FakeWorker(Capabilities("b"), deferred)
        self.assertEqual(self.dispatch(busy), 75)
        self.assertEqual(busy.history, ["submitted", "deferred"])
        self.assertFalse(busy.response.child_started)
        self.assertTrue(self.node.response.child_started)

    def test_unknown_and_stale_results_never_fall_back(self):
        for state in ("submitted", "accepted", "running", "unknown"):
            result = WorkerResult("job", "try-1", state, None, state == "running")
            with self.assertRaises(RuntimeError):
                self.dispatch(FakeWorker(Capabilities("a"), result))
        with self.assertRaises(ValueError):
            self.dispatch(self.node, Submission("job", "try-2"))
        with self.assertRaises(ValueError):
            self.dispatch(self.node, Submission("other", "try-1"))
        cancelled = WorkerResult("job", "try-1", "cancelled", 130, True)
        self.assertEqual(self.dispatch(FakeWorker(Capabilities("a"), cancelled)), 130)

    def test_invalid_metadata(self):
        for args in (("completed", None, True), ("deferred", 75, True), ("unknown", 0, False),
                     ("cancelled", None, None), ("completed", False, True), ("bad", 0, True)):
            self.assertRaises(ValueError, WorkerResult, "job", "try-1", *args)
        for invalid in ("", "private/name", "a" * 65, None):
            self.assertRaises(ValueError, Submission, invalid, "try-1")
        self.assertRaises(ValueError, WorkerResult, "job", "try-1", "unknown", version=True)
        self.assertRaises(ValueError, WorkerResult, "job", "try-1", "unknown", version=2)


if __name__ == "__main__":
    unittest.main()
