"""Explicit SSH client and single-request worker for a trusted Linux account."""

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import select
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(HERE))

from job_spec import MAX_REQUEST_GIB, parse_job
from lease_store import Key, LeaseStore
from placement import Requirements
from remote_stream import MARKER, exchange, packet, read_frame, ssh_command, supervise
from worker import Capabilities, Submission, WorkerResult
import workspace


ERRORS = (EOFError, KeyError, OSError, RuntimeError, TypeError, ValueError,
          sqlite3.Error, subprocess.SubprocessError)


def document(path):
    def unique(pairs):
        obj = dict(pairs)
        if len(pairs) != len(obj):
            raise ValueError("duplicate field")
        return obj

    with Path(path).open("rb") as stream:
        text = stream.read(65537)
    if len(text) > 65536:
        raise ValueError("oversized configuration")
    obj = json.loads(text, object_pairs_hook=unique)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    return obj


def prepare(worker_id, config, argv):
    if config.keys() - {"job", "inputs", "changes", "cwd", "revision", "dependency",
                        "artifacts", "stdin"}:
        raise ValueError("unknown remote field")
    if config.get("stdin", "null") != "null":
        raise ValueError("remote stdin must be null")
    job = parse_job(json.dumps(config["job"]), max_job_gib=MAX_REQUEST_GIB)
    Key(job.job_id, job.attempt_id, worker_id)
    paths = workspace.validate_paths(config.get("artifacts", []))
    snapshot = workspace.build_snapshot(
        Path.cwd(), config["revision"], inputs=config["inputs"],
        dependency=config["dependency"], cwd=config.get("cwd", "."),
        changes=config.get("changes", []),
    )
    return dict(version=1, worker_id=worker_id, job=job.to_dict(), snapshot=snapshot,
                artifacts=paths, argv=argv, stdin="null")


def identity(request):
    return Key(request["job"]["job_id"], request["job"]["attempt_id"], request["worker_id"])


def validate_offer(request, policy):
    key = identity(request)
    job = parse_job(json.dumps(request["job"]), max_job_gib=MAX_REQUEST_GIB)
    # Authorize the entire requested range before local admission can choose a grant.
    offer = Requirements.from_job(job, cpus=job.cpu_max, workspace="snapshot")
    submission = Submission(offer.job_id, offer.attempt_id, request["version"],
                            runtime=offer.runtime, workspace=offer.workspace)
    submission.check(Capabilities(policy["worker_id"], workspaces=("snapshot",)))
    if key.worker_id != policy["worker_id"] or request["stdin"] != "null":
        raise ValueError("incorrect worker or unsupported stdin")
    if policy.get("draining", False) is not False or policy.get("profile", "workstation") not in (
        "workstation", "dedicated"
    ):
        raise ValueError("worker unavailable")
    argv = request["argv"]
    if not isinstance(argv, list) or not argv or not argv[0] or not all(
        isinstance(arg, str) and "\0" not in arg for arg in argv
    ):
        raise ValueError("expected an argument vector")
    workspace.validate_paths(request["artifacts"])
    for field, value in (("cpus", offer.cpus), ("memory_gib", offer.memory_gib),
                         ("queue_s", job.queue_s), ("timeout_s", job.timeout_s)):
        if type(policy[field]) is not int or value > policy[field]:
            raise ValueError("offer outside worker policy")
    return job


def environment(job, decision, profile):
    env = {name: os.environ[name] for name in (
        "HOME", "USER", "LOGNAME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"
    ) if name in os.environ}
    env.update(PATH="/usr/bin:/bin", LANG="C.UTF-8", OS_CHECK_JOB=json.dumps(job.to_dict()),
               OS_CHECK_DECISION_FILE=str(decision), OS_CHECK_PROFILE=profile)
    return env


def cleanup_confirmed(scope):
    from check_pool import UNIT, pool_path

    if not UNIT.fullmatch(scope):
        return False
    group = pool_path()
    for _ in range(60):
        try:
            if "populated 0" in (group / scope / "cgroup.events").read_text().splitlines():
                return True
        except FileNotFoundError:
            return not any(entry.name == scope for entry in group.iterdir())
        time.sleep(0.2)
    return False


def claim(store, key):
    if store.submit(key).key == key:
        store.accept(key)
        if store.claim_start(key):
            return
    raise RuntimeError("job already owned or offer expired")


def ledger(name, lease_s=30):
    root = Path.home() / ".local" / "state" / "os-run-check"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return LeaseStore(root / name, lease_s=lease_s)


def local_run(request, job, profile, cwd, store, control, output):
    key = identity(request)

    def renew():
        record = store.renew(key)
        if record.cancel_requested or record.state != "running":
            raise RuntimeError("attempt revoked")

    with tempfile.TemporaryDirectory(prefix="osrc-decision-") as folder:
        decision = Path(folder) / "decision.json"
        rc = supervise(
            [str(HERE / "run-check"), "--", *request["argv"]], cwd,
            environment(job, decision, profile), control, output, renew, lambda: store.cancel(key),
            job.queue_s + job.timeout_s + 90,
        )
        info = document(decision)
    if (info["job_id"], info["attempt_id"], info["exit"]) != (key.job_id, key.attempt_id, rc):
        raise RuntimeError("mismatched foreground result")
    state = {"finished": "completed", "deferred": "deferred", "failed": "failed",
             "cancelled": "cancelled"}[info["state"]]
    outcome = WorkerResult(key.job_id, key.attempt_id, state, rc, info["child_started"])
    if state != "deferred" and not cleanup_confirmed(info["scope"]):
        raise RuntimeError("scope cleanup unconfirmed")
    store.finish(key, state, exit_code=rc, child_started=outcome.child_started,
                 cleaned=True, cpu_us=info.get("cpu_us"))
    return outcome


def envelope(request, outcome, artifacts=None):
    return dict(worker_id=request["worker_id"], content_id=request["snapshot"]["content_id"],
                result=asdict(outcome), artifacts=artifacts)


def execute(request, policy, control, output):
    from check_pool import current_host
    from policy import derive_policy

    key = identity(request)
    claimed = False
    try:
        job = validate_offer(request, policy)
        # Refuse before claiming an attempt. The wrapper checks fresh limits again.
        profile = policy.get("profile", "workstation")
        destination = derive_policy(current_host(), {"OS_CHECK_PROFILE": profile})
        if job.memory_gib > destination.max_job_gib:
            raise ValueError("offer exceeds destination memory limit")
        with workspace.stage(request["snapshot"], dependency=policy["dependency"]) as cwd:
            store = ledger("worker.sqlite")
            claim(store, key)
            claimed = True
            try:
                result = local_run(request, job, profile, cwd, store, control, output)
            except BaseException:
                store.unreachable(key)
                raise
            files = None
            if result.state == "completed":
                try:
                    files = workspace.collect_artifacts(
                        cwd, request["artifacts"], job_id=key.job_id,
                        attempt_id=key.attempt_id, snapshot=request["snapshot"],
                    )
                except (ValueError, OSError):
                    pass  # Preserve the confirmed exit. Missing manifest is explicit.
        return envelope(request, result, files)
    except ValueError:
        if claimed:
            raise
        return envelope(request, WorkerResult(key.job_id, key.attempt_id, "failed", 64, False))


def serve(path):
    import pwd
    import check_pool

    policy = document(path)
    if (not os.geteuid() or os.getuid() != os.geteuid()
            or pwd.getpwuid(os.geteuid()).pw_name != policy["user"]
            or os.environ.get("SSH_ORIGINAL_COMMAND") != MARKER):
        raise ValueError("worker login not enrolled")
    if getattr(check_pool, "DECISION_VERSION", None) != 1:
        raise RuntimeError("local scheduler lacks confirmed result support")
    source, sink = sys.stdin.buffer, sys.stdout.buffer
    _, data = read_frame(source, (b"Q",))
    if select.select([source], [], [], 0)[0]:
        raise EOFError("closed request channel")
    response = execute(json.loads(data), policy, source, sink)
    sink.write(packet(b"R", response))
    sink.flush()
    return 0


def verify(request, response):
    key = identity(request)
    result = WorkerResult(**response["result"])
    result.check(Submission(key.job_id, key.attempt_id, workspace="snapshot"))
    if (response["worker_id"] != key.worker_id
            or response["content_id"] != request["snapshot"]["content_id"]
            or result.state not in {"completed", "failed", "cancelled", "deferred"}):
        raise ValueError("unconfirmed remote result")
    if response["artifacts"] is not None:
        workspace.validate_artifacts(
            response["artifacts"], request["artifacts"], job_id=key.job_id,
            attempt_id=key.attempt_id, snapshot=request["snapshot"],
        )
    return result


def dispatch(node, request, store, stdout, stderr):
    key = identity(request)
    claim(store, key)
    try:
        response = exchange(node, request, stdout, stderr)
        result = verify(request, response)
        store.finish(key, result.state, exit_code=result.exit_code,
                     child_started=result.child_started, cleaned=True)
        return envelope(request, result, response["artifacts"])
    except (KeyboardInterrupt, *ERRORS) as exc:
        if isinstance(exc, KeyboardInterrupt):
            store.cancel(key)
        store.unreachable(key)
        return envelope(request, WorkerResult(key.job_id, key.attempt_id, "unknown"))


def interrupt(*_):
    raise KeyboardInterrupt


def main(args):
    if not sys.platform.startswith("linux"):
        raise RuntimeError("requires Linux")
    if os.getenv("OS_RUN_CHECK_ACTIVE") or os.getenv("OS_W2_CHECK"):
        raise ValueError("nested invocation refused")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    signal.signal(signal.SIGALRM, interrupt)
    if len(args) == 2 and args[0] == "--serve":
        return serve(args[1])
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("config", "worker", "request", "result"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    options = parser.parse_args(args)
    if options.cmd[:1] != ["--"] or len(options.cmd) < 2:
        parser.error("expected -- COMMAND [ARG ...]")
    node = document(options.config)[options.worker]
    ssh_command(node)
    config = document(options.request)
    if config.get("stdin", "null") != "null":
        parser.error("only stdin mode 'null' is supported")
    request = prepare(options.worker, config, options.cmd[1:])
    job = request["job"]
    store = ledger("controller.sqlite", job["timeout_s"] + job["queue_s"] + 120)
    with open(options.result, "x", encoding="utf-8") as out:
        signal.alarm(job["timeout_s"] + job["queue_s"] + 120)
        try:
            response = dispatch(node, request, store, sys.stdout.buffer, sys.stderr.buffer)
        finally:
            signal.alarm(0)
        json.dump(response, out, separators=(",", ":"))
    code = response["result"]["exit_code"]
    return 70 if code is None else code


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (KeyboardInterrupt, *ERRORS):
        print("remote-check: no confirmed result, reconcile before retry", file=sys.stderr)
        sys.exit(70)
