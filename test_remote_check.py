"""Offline only. No SSH client, user manager, real scope or payload is launched."""

import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import check_pool as pool
import remote_check as remote
import remote_stream as wire
from job_spec import parse_job
from lease_store import LeaseStore
from policy import GIB, Host, derive_policy
from worker import WorkerResult


def example():
    snap = dict(version=1, revision="a" * 40, cwd=".", dependency="py311-a",
                files=[dict(path="check.txt", data="aGk=", mode="100644")])
    raw = json.dumps(snap, sort_keys=True, separators=(",", ":")).encode()
    snap["content_id"] = hashlib.sha256(raw).hexdigest()
    job = dict(version=1, job_id="j1", attempt_id="a1", memory_gib=2,
               queue_s=10, timeout_s=30)
    return dict(version=1, worker_id="node-1", job=job, snapshot=snap,
                argv=["tool", "--", "literal & $HOME"], artifacts=["report"], stdin="null")


class RemoteChecks(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = LeaseStore(Path(directory.name) / "client.sqlite")
        self.worker = LeaseStore(Path(directory.name) / "worker.sqlite")
        self.policy = dict(worker_id="node-1", user="checks", cpus=2, memory_gib=4,
                           timeout_s=60, queue_s=30, dependency="py311-a")
        self.request = example()
        self.out, self.err = BytesIO(), BytesIO()
        self.host = Host(64, 64, 32, 128 * GIB)
        destination = patch.object(pool, "current_host", return_value=self.host)
        self.destination = destination.start()
        self.addCleanup(destination.stop)

    def send(self):
        return remote.dispatch({}, self.request, self.db, self.out, self.err)

    def prepare(self, job):
        snap = self.request["snapshot"]
        config = dict(job=job, revision=snap["revision"], dependency=snap["dependency"],
                      inputs=["check.txt"])
        with patch.object(remote.workspace, "build_snapshot", return_value=snap):
            return remote.prepare("node-1", config, self.request["argv"])

    def test_remote_memory_bound_and_defaults(self):
        job = self.request["job"]
        limit = 2**31 - 1
        policy = dict(self.policy, profile="dedicated", memory_gib=limit + 1)
        request = self.prepare(dict(job, memory_gib=limit))
        self.assertEqual(remote.validate_offer(request, policy).memory_gib, limit)
        with patch.object(remote.workspace, "build_snapshot") as stage:
            with self.assertRaisesRegex(ValueError, "memory_gib"):
                remote.prepare("node-1", {"job": dict(job, memory_gib=limit + 1)}, ["tool"])
            stage.assert_not_called()
        request["job"]["memory_gib"] = limit + 1
        with self.assertRaisesRegex(ValueError, "memory_gib"):
            remote.validate_offer(request, policy)
        self.assertRaises(ValueError, parse_job, json.dumps(dict(job, memory_gib=32)))
        del job["memory_gib"]
        for kind, expected in (("light", (2, 2)), ("normal", (4, 8)), ("heavy", (4, 20))):
            request = self.prepare({**job, "class": kind})
            resolved = remote.validate_offer(request, policy)
            self.assertEqual((resolved.memory_min_gib, resolved.memory_gib), expected)
        self.destination.assert_not_called()

    def test_dedicated_memory_reaches_final_admission_unchanged(self):
        request = self.prepare(dict(self.request["job"], memory_gib=32))
        policy = dict(self.policy, profile="dedicated", memory_gib=32)
        self.addCleanup(pool.set_policy, pool.POLICY)

        def wrapper(_, cwd, env, *_args):
            self.assertEqual(env["OS_CHECK_PROFILE"], "dedicated")
            pool.set_policy(derive_policy(self.host, env))
            self.assertEqual(pool.MAX_JOB_GIB, 112)
            with patch.dict(os.environ, env, clear=True):
                job = pool.job_for(request["argv"])
            self.assertEqual((job.memory_min_gib, job.memory_gib), (32, 32))
            self.assertEqual(pool.budget(128 * GIB, [], job.memory_gib, job.memory_min_gib), 32)
            self.assertEqual(pool.budget(47 * GIB, [], job.memory_gib, job.memory_min_gib), 0)
            row = dict(job_id="j1", attempt_id="a1", state="finished", exit=0,
                       child_started=True, scope="test")
            Path(env["OS_CHECK_DECISION_FILE"]).write_text(json.dumps(row))
            return 0

        with patch.object(remote, "ledger", return_value=self.worker), patch.object(
            remote, "supervise", side_effect=wrapper
        ), patch.object(remote, "cleanup_confirmed", return_value=True):
            reply = remote.execute(request, policy, None, None)
        self.assertEqual(remote.verify(request, reply).state, "completed")

    def test_enrollment_profile_and_parent_each_reject_large_request(self):
        policy = dict(self.policy, profile="dedicated", memory_gib=32)
        parent = Host(64, 64, 32, 128 * GIB, ancestor_memory_bytes=32 * GIB)
        for name, host, enrollment, floor in (
            ("enrollment", self.host, dict(policy, memory_gib=31), 32),
            ("workstation", self.host, dict(policy, profile="workstation"), 32),
            ("parent", parent, policy, 32),
            ("flexible", parent, policy, 8),
        ):
            with (self.subTest(name=name), patch.object(remote.workspace, "stage") as stage,
                  patch.object(remote, "ledger") as ledger):
                request = self.prepare(dict(self.request["job"], memory_gib=32, memory_min_gib=floor))
                self.destination.return_value = host
                reply = remote.execute(request, enrollment, None, None)
                result = remote.verify(request, reply)
                self.assertEqual((result.state, result.exit_code, result.child_started),
                                 ("failed", 64, False))
                stage.assert_not_called()
                ledger.assert_not_called()

    def test_forced_command_enrollment_and_support_required(self):
        account = SimpleNamespace(getpwuid=lambda uid: SimpleNamespace(pw_name="checks"))
        with patch.dict(sys.modules, {"pwd": account, "check_pool": SimpleNamespace()}), patch.object(
            os, "getuid", return_value=123, create=True
        ), patch.object(os, "geteuid", return_value=123, create=True), patch.object(
            remote, "document", return_value=self.policy
        ), patch.dict(os.environ, {}, clear=True), patch.object(remote, "read_frame") as read:
            self.assertRaises(ValueError, remote.serve, "worker.json")
            os.environ["SSH_ORIGINAL_COMMAND"] = wire.MARKER
            self.assertRaises(RuntimeError, remote.serve, "worker.json")
            with patch.object(os, "geteuid", return_value=0):
                self.assertRaises(ValueError, remote.serve, "worker.json")
            read.assert_not_called()

    def test_foreground_exit_manifest_and_no_duplicate_launch(self):
        staged = []

        def wrapper(argv, cwd, env, *_):
            self.assertEqual(argv[1:], ["--", *self.request["argv"]])
            self.assertNotIn("DUMMY_SECRET", env)
            self.assertEqual((cwd / "check.txt").read_text(), "hi")
            staged.append(cwd)
            (cwd / "report").write_bytes(b"OK")
            row = dict(job_id="j1", attempt_id="a1", state="finished", exit=75,
                       child_started=True, scope="test", cpu_us=123)
            Path(env["OS_CHECK_DECISION_FILE"]).write_text(json.dumps(row))
            return 75

        def loopback(_, request, stdout, stderr):
            reply = remote.execute(request, self.policy, BytesIO(), BytesIO())
            frames = wire.packet(b"O", b"out\0") + wire.packet(b"E", b"err")
            return wire.receive(BytesIO(frames + wire.packet(b"R", reply)), stdout, stderr)

        with patch.dict(os.environ, DUMMY_SECRET="private"), patch.object(
            remote, "supervise", side_effect=wrapper
        ) as launch, patch.object(remote, "ledger", return_value=self.worker), patch.object(
            remote, "cleanup_confirmed", return_value=True
        ), patch.object(remote, "exchange", side_effect=loopback):
            reply = self.send()
            self.assertEqual(reply["result"]["state"], "completed")
            self.assertEqual(reply["result"]["exit_code"], 75)
            self.assertEqual(reply["artifacts"]["payloads"], {"report": "T0s="})
            self.assertEqual(self.worker.accounting().cpu_us, 123)
            self.assertEqual(self.db.accounting().reservations, ())
            self.assertEqual((self.out.getvalue(), self.err.getvalue()), (b"out\0", b"err"))
            self.assertFalse(staged[0].exists())
            self.assertRaises(RuntimeError, self.send)
            self.assertRaises(RuntimeError, remote.execute, self.request, self.policy, None, None)
            launch.assert_called_once()
            reply["artifacts"]["manifest"]["content_id"] = "b" * 64
            self.assertRaises(ValueError, remote.verify, self.request, reply)

    def test_deferral_without_child(self):
        def wrapper(_, cwd, env, *_args):
            info = dict(job_id="j1", attempt_id="a1", state="deferred", exit=75,
                        child_started=False)
            Path(env["OS_CHECK_DECISION_FILE"]).write_text(json.dumps(info))
            return 75

        with patch.object(remote, "ledger", return_value=self.worker), patch.object(
            remote, "supervise", side_effect=wrapper
        ):
            response = remote.execute(self.request, self.policy, None, None)
            self.assertFalse(remote.verify(self.request, response).child_started)
            self.assertEqual(response["result"]["state"], "deferred")
            self.assertIsNone(response["artifacts"])

    def test_rejection_before_launch(self):
        for change in (
            lambda req: req.update(stdin="tty"),
            lambda req: req.update(version=2),
            lambda req: req.update(worker_id="node-2"),
            lambda req: req["job"].update(cpu_max=4),
            lambda req: req["job"].update(memory_gib=5),
            lambda req: req["job"].update(timeout_s=61),
            lambda req: req["snapshot"].update(dependency="stale"),
            lambda req: req["snapshot"].update(content_id="b" * 64),
            lambda req: req.update(artifacts=["../bad"]),
        ):
            req = example()
            change(req)
            with patch.object(remote, "ledger") as ledger, patch.object(remote, "supervise") as run:
                reply = remote.execute(req, self.policy, None, None)
                self.assertEqual(reply["result"]["state"], "failed")
                self.assertFalse(reply["result"]["child_started"])
                ledger.assert_not_called()
                run.assert_not_called()

    def test_drain_rejects_without_leaking_client_reservation(self):
        self.policy["draining"] = True
        with patch.object(remote, "exchange", side_effect=lambda *_: remote.execute(
            self.request, self.policy, None, None
        )), patch.object(remote, "ledger") as ledger:
            response = self.send()
            self.assertEqual(response["result"]["state"], "failed")
            self.assertEqual(self.db.accounting().reservations, ())
            ledger.assert_not_called()

    def test_no_staging_for_unsupported_streams_or_missing_ids(self):
        with patch.object(remote.workspace, "build_snapshot") as stage:
            self.assertRaises(ValueError, remote.prepare, "node-1", {"stdin": "tty"}, ["true"])
            self.assertRaises(ValueError, remote.prepare, "node-1", {"job": {"version": 1}}, ["true"])
            stage.assert_not_called()

    def test_unconfirmed_transport_is_never_retried(self):
        for index, failure in enumerate([OSError(), EOFError(), KeyboardInterrupt()]):
            name = f"job{index}"
            self.request["job"]["job_id"] = name
            with patch.object(remote, "exchange", side_effect=failure) as transport:
                reply = self.send()
                self.assertEqual(reply["result"]["state"], "unknown")
                self.assertIsNone(reply["result"]["exit_code"])
                record = self.db.get(name)
                self.assertEqual(record.cancel_requested, isinstance(failure, KeyboardInterrupt))
                self.assertRaises(RuntimeError, self.send)
                transport.assert_called_once()
        self.assertEqual(len(self.db.accounting().reservations), 3)

    def test_mismatched_attempt_and_scope_cleanup(self):
        reply = remote.envelope(self.request, WorkerResult("j1", "late", "completed", 0, True))
        self.assertRaises(ValueError, remote.verify, self.request, reply)
        with patch.object(remote, "ledger", return_value=self.worker), patch.object(
            remote, "supervise", return_value=0
        ), patch.object(remote, "document", return_value=dict(
            job_id="j1", attempt_id="a1", exit=0, child_started=True, scope="test", state="finished"
        )), patch.object(remote, "cleanup_confirmed", return_value=False):
            self.assertRaises(RuntimeError, remote.execute, self.request, self.policy, None, None)
            self.assertEqual(self.worker.get("j1").state, "unknown")


class StreamChecks(unittest.TestCase):
    def test_ssh_exit_must_confirm_result(self):
        client = MagicMock()
        client.__enter__.return_value = client
        client.stdout = BytesIO(wire.packet(b"R", {"ok": True}))
        client.wait.return_value = 255
        with patch.object(wire, "ssh_command", return_value=["ssh"]), patch.object(
            wire.subprocess, "Popen", return_value=client
        ):
            self.assertRaises(OSError, wire.exchange, {}, example(), BytesIO(), BytesIO())
            client.stdin.write.assert_called_once_with(wire.packet(b"Q", example()))

    def test_enrollment_and_constant_remote_command(self):
        node = dict(user="checks", host="node.example", known_hosts="/pinned", identity_file="/id")
        with patch.object(Path, "is_file", return_value=True):
            cmd = wire.ssh_command(node)
            self.assertIn("-oStrictHostKeyChecking=yes", cmd)
            self.assertEqual(cmd[-2:], ["checks@node.example", wire.MARKER])
            for invalid in (dict(user="root"), dict(host="-oOption"), dict(known_hosts="/a b")):
                self.assertRaises(ValueError, wire.ssh_command, {**node, **invalid})

    def test_partial_or_oversized_frame(self):
        for raw in (b"", wire.packet(b"O", b"abcd")[:-1]):
            self.assertRaises(EOFError, wire.receive, BytesIO(raw), BytesIO(), BytesIO())
        huge = wire.HEADER.pack(b"O", wire.CHUNK + 1)
        self.assertRaises(ValueError, wire.receive, BytesIO(huge), BytesIO(), BytesIO())

    def test_backpressure_keeps_cancel_channel_readable(self):
        proc, control, output = MagicMock(), MagicMock(), MagicMock()
        proc.poll.return_value = None
        selector = MagicMock()
        selector.__enter__.return_value = selector
        selector.select.side_effect = [
            [(SimpleNamespace(fileobj=f), 1)] for f in (proc.stdout, output, control)
        ]
        with patch.object(wire.selectors, "DefaultSelector", return_value=selector), patch.object(
            os, "read", return_value=b"x" * wire.CHUNK
        ) as read, patch.object(os, "write", return_value=5):
            self.assertRaises(EOFError, wire.pump, proc, control, output, lambda: None, 60)
        read.assert_called_once()
        selector.unregister.assert_any_call(proc.stdout)
        selector.unregister.assert_any_call(proc.stderr)
        self.assertEqual(selector.unregister.call_count, 2)

    def test_cancellation_reaches_wrapper(self):
        proc, cancelled = MagicMock(), MagicMock()
        proc.__enter__.return_value = proc
        proc.poll.return_value = None
        with patch.object(wire.subprocess, "Popen", return_value=proc), patch.object(
            wire, "pump", side_effect=EOFError()
        ):
            self.assertRaises(EOFError, wire.supervise, [], ".", {}, None, None, None, cancelled, 5)
        cancelled.assert_called_once()
        proc.send_signal.assert_called_once()
