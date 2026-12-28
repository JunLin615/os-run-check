"""Synthetic Git inputs and local staging only. No worker, login or controller needed."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

import workspace as ws


@unittest.skipUnless(shutil.which("git"), "requires Git for a temporary local repository")
class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.original = Path(tmp.name)
        (cls.original / "src").mkdir()
        (cls.original / "src/code.py").write_bytes(b"base\n")
        (cls.original / "other").write_bytes(b"unrelated\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)

        def git(*args):
            return subprocess.check_output(
                [shutil.which("git"), "-C", str(cls.original), "-c", "user.name=Test",
                 "-c", "user.email=test@example.invalid", "-c", "core.autocrlf=false", *args],
                env=env,
            ).decode().strip()

        git("init", "--quiet")
        git("add", "--", "src/code.py", "other")
        git("commit", "-qm", "synthetic")
        cls.revision = git("rev-parse", "HEAD")
        cls.clean = ws.build_snapshot(cls.original, cls.revision, inputs=["src/code.py"],
                                      dependency="py-v1", cwd="src")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / "repo"
        shutil.copytree(self.original, self.repo)
        self.stage = self.base / "work"
        self.stage.mkdir()
        self.file = self.repo / "src/code.py"
        self.identity = dict(job_id="task", attempt_id="try1", snapshot=self.clean)

    def snapshot(self, **overrides):
        options = dict(inputs=["src/code.py"], dependency="py-v1", cwd="src")
        options.update(overrides)
        return ws.build_snapshot(self.repo, self.revision, **options)

    def test_overlay_is_pinned_and_isolated_per_attempt(self):
        self.file.write_bytes(b"first\n")
        first = self.snapshot(changes=["src/code.py"])
        self.file.write_bytes(b"second\n")
        second = self.snapshot(changes=["src/code.py"])
        self.assertEqual(self.snapshot(), self.clean)
        self.assertNotEqual(first["content_id"], second["content_id"])
        barrier = Barrier(2)

        def run(snapshot):
            with ws.stage(json.loads(json.dumps(snapshot)), dependency="py-v1", base=self.stage) as cwd:
                self.assertEqual(list(cwd.parent.iterdir()), [cwd])
                before = (cwd / "code.py").read_bytes()
                (cwd / "code.py").write_bytes(b"inside")
                barrier.wait(timeout=5)
                return cwd, before

        with ThreadPoolExecutor(max_workers=2) as pool:
            (a, raw_a), (b, raw_b) = pool.map(run, [first, second])
        self.assertNotEqual(a, b)
        self.assertEqual((raw_a, raw_b), (b"first\n", b"second\n"))
        self.assertEqual(self.file.read_bytes(), b"second\n")
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_unsupported_revisions_paths_and_dirty_states(self):
        for revision in ("HEAD", "main", self.revision[:8], "0" * 40):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                ws.build_snapshot(self.repo, revision, inputs=["other"], dependency="py-v1")
        for path in ("", ".", "../x", "/tmp/x", "a/./b", "a//b", "a\\b", "C:x",
                     "a/.env.local", ".git/index", "id_rsa", "x.key", "aux", ".ssh/config",
                     "node_modules/x", "missing", "src"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.snapshot(inputs=[path], cwd=".")
        with self.assertRaises(ValueError):
            self.snapshot(changes=["other"])
        with self.assertRaises(ValueError):
            self.snapshot(cwd="absent")
        self.file.unlink()
        with self.assertRaises((OSError, ValueError)):
            self.snapshot(changes=["src/code.py"])

    def test_artifact_selection_preflight(self):
        self.assertEqual(ws.validate_paths(["z", "a"]), ["a", "z"])
        for names in ("abc", ["a", "a"], ["A", "a"], ["a", "A/b"], ["../x"], ["a"] * 129):
            with self.subTest(names=names), self.assertRaises(ValueError):
                ws.validate_paths(names)

    def test_interrupted_transfer_missing_dependency_and_stale_cache(self):
        stale = self.stage / self.clean["content_id"]
        stale.mkdir()
        (stale / "code.py").write_bytes(b"stale")
        with self.assertRaises(ValueError):
            with ws.stage(self.clean, dependency="py-v2", base=self.stage):
                self.fail("dependency mismatch")
        damaged = deepcopy(self.clean)
        damaged["files"][0]["data"] = "YQ=="
        with self.assertRaises(ValueError):
            with ws.stage(damaged, dependency="py-v1", base=self.stage):
                self.fail("stale content ID")
        with self.assertRaises(ConnectionError):
            with ws.stage(self.clean, dependency="py-v1", base=self.stage) as cwd:
                self.assertEqual((cwd / "code.py").read_bytes(), b"base\n")
                raise ConnectionError("simulated disconnect")
        self.assertEqual(list(self.stage.iterdir()), [stale])
        self.assertEqual((stale / "code.py").read_bytes(), b"stale")

    def test_transfer_bounds_and_rejection_after_first_write(self):
        snap = self.snapshot(inputs=["other", "src/code.py"])
        for path, data in (("src/code.py", "%"), ("../out", "YQ=="), (".env", "YQ==")):
            bad = deepcopy(snap)
            bad["files"][1].update(path=path, data=data)
            bad["content_id"] = ws._content_id(bad)
            with self.assertRaises(ValueError):
                with ws.stage(bad, dependency="py-v1", base=self.stage):
                    self.fail("bad transfer")
            self.assertFalse((self.base / "out").exists())
            self.assertEqual(list(self.stage.iterdir()), [])
        with patch.object(ws, "SOURCE_LIMIT", 2), self.assertRaises(ValueError):
            with ws.stage(self.clean, dependency="py-v1", base=self.stage):
                self.fail("source limit")
        self.assertEqual(list(self.stage.iterdir()), [])

    def test_return_exact_manifest_and_verify_against_client_inputs(self):
        paths = ["out/result"]
        with ws.stage(self.clean, dependency="py-v1", base=self.stage) as cwd:
            (cwd / "out").mkdir()
            (cwd / "out/result").write_bytes(b"ok")
            (cwd / "out/ignored").write_bytes(b"private")
            result = ws.collect_artifacts(cwd, paths, **self.identity)
            self.assertNotIn("ignored", json.dumps(result))
            with self.assertRaises((ValueError, OSError)):
                ws.collect_artifacts(cwd, ["missing"], **self.identity)
            with patch.object(ws, "ARTIFACT_LIMIT", 1), self.assertRaises(ValueError):
                ws.collect_artifacts(cwd, paths, **self.identity)
        self.assertEqual(ws.validate_artifacts(result, paths, **self.identity), {"out/result": b"ok"})
        for key in ("job_id", "attempt_id", "revision", "content_id"):
            bad = deepcopy(result)
            bad["manifest"][key] = "wrong"
            with self.assertRaises(ValueError):
                ws.validate_artifacts(bad, paths, **self.identity)
        for payload in ({}, {"out/result": "bm8="}, {"out/result": "b2s=", "other": ""}):
            with self.assertRaises(ValueError):
                ws.validate_artifacts(dict(result, payloads=payload), paths, **self.identity)

    @unittest.skipUnless(os.name == "posix", "symlink fixture on POSIX only")
    def test_no_symlink_artifacts_or_source_overlays(self):
        self.file.unlink()
        self.file.symlink_to(self.repo / "other")
        with self.assertRaises(ValueError):
            self.snapshot(changes=["src/code.py"])
        with ws.stage(self.clean, dependency="py-v1", base=self.stage) as cwd:
            (cwd / "link").symlink_to(self.repo, target_is_directory=True)
            with self.assertRaises(ValueError):
                ws.collect_artifacts(cwd, ["link/other"], **self.identity)


if __name__ == "__main__":
    unittest.main()
