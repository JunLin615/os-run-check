# Explicit foreground jobs over SSH

`run-check` stays local. The separate `remote_check.py` client submits one
foreground command to one named, pre-enrolled Linux account. It has no default
worker and no automatic retry or fallback. Only use it for mutually trusted
operators, callers, repositories and workers. A caller can execute arbitrary
commands as the enrolled user, including access to that user's files.
Staging, team names and the environment allowlist provide no sandbox.

## Enrollment

Use an existing approved SSH service, a dedicated non-root test account and
the same reviewed scheduler revision at both ends. The worker needs a working
systemd user manager, cgroup v2 controllers and the dependency environment
named in its enrollment. Confirm the user manager is usable in the noninteractive
login. The adapter starts no listener.

The SSH administrator must bind the approved controller key to a forced
command with PTY, forwarding and user startup hooks disabled. The command
must invoke the trusted installed worker outside the checkout being tested.
For example, a configured command could be
`/usr/bin/python3 -I /opt/os-run-check/remote_check.py --serve /etc/osrc/worker.json`.
The client requests only the literal SSH command `os-run-check-v1`. The
worker checks `SSH_ORIGINAL_COMMAND` and its effective account against the
enrollment. SSH performs authentication and authorization. The marker alone
does not authenticate a caller. Keep the installation and policy under
operator control. No keys or real enrollment files belong in the repository.

Example worker policy in `worker.json`

```json
{
  "worker_id": "node-1", "user": "checks", "dependency": "py311-a",
  "cpus": 2, "memory_gib": 4, "queue_s": 60, "timeout_s": 120,
  "profile": "workstation", "draining": false
}
```

The operator verifies the dependency identity out of band. Change it when
the installed environment changes. New sessions reject mismatches and a
draining worker. The CPU maximum, memory target and both deadlines must fit
the worker policy. The optional profile defaults to `workstation`. Each
request still enters the local queue through `run-check` for current
capacity, pressure and enforceable scope limits. This direct path uses no
inventory heartbeat and makes no advance cluster reservation.

Version 1 accepts an explicit `memory_gib` from 1 through 2,147,483,647
whole GiB, the same integer range used by `--plan` to diagnose oversized
requests. Omitting it keeps the [job defaults](jobs.md) of 2 GiB for light,
4–8 GiB for normal and 4–20 GiB for heavy jobs. Eligible [small jobs](small-jobs.md)
can still receive a 2 GiB grant.

Before staging, the worker checks the full target against both enrollment
and the [effective job limit](policy.md) for its profile and parent cgroups.
For example, a 32 GiB target requires a dedicated worker enrolled for at
least 32 GiB with at least that much capacity after reserves. A workstation
allows at most 20 GiB per job. The local scheduler checks current limits
again at admission. Only an explicit lower `memory_min_gib` permits a
smaller grant for an explicit target.

The worker forwards only its own `HOME`, `USER`, `LOGNAME`, `XDG_RUNTIME_DIR`
and `DBUS_SESSION_BUS_ADDRESS` when present. It sets a fixed system PATH,
C.UTF-8 locale, profile, resolved job JSON and private decision file.
The local wrapper sets worker-library controls. The controller supplies no
environment, shell fragments for SSH, or remote checkout path.

Example private controller map in `trusted.json`

```json
{
  "node-1": {
    "host": "node-1.example.org", "user": "checks",
    "known_hosts": "/private/osrc/pinned-hosts",
    "identity_file": "/private/osrc/controller-key"
  }
}
```

Use an operator-verified host key and an explicitly authorized, noninteractive
identity. The client uses OpenSSH in batch mode with a pinned host file,
strict checking, no SSH agent, no forwarding and no personal SSH config.
This version uses the default SSH port. Enrollment paths must be absolute
with only letters, digits, slashes, underscores, dots and hyphens.

## Opt-in two-host smoke procedure

1. On an idle, authorized test pair, check both installations and confirm
   local `./run-check --status` on the worker. Use a disposable repository
   containing a harmless tracked file `check.txt`. From its root, record the
   full commit ID from `git rev-parse HEAD`. Use fresh opaque IDs for each
   independent test. Place the following request in a private folder outside
   the repository, substituting that commit ID.

```json
{
  "job": {
    "version": 1, "job_id": "smoke-a", "attempt_id": "a1",
    "class": "light", "memory_gib": 2, "queue_s": 30, "timeout_s": 60
  },
  "revision": "<full commit ID>", "dependency": "py311-a",
  "inputs": ["check.txt"], "cwd": ".", "artifacts": ["report.txt"],
  "stdin": "null"
}
```

2. Submit the following from the disposable repository root. The result
   path must be new. Keep results private, as they can contain file contents.

```bash
/usr/bin/python3 -I /opt/os-run-check/remote_check.py \
  --config /private/osrc/trusted.json --worker node-1 \
  --request /private/osrc/job.json --result /private/osrc/result.json -- \
  python3 -c 'import sys,pathlib as p; print("out"); print("err",file=sys.stderr); p.Path("report.txt").write_bytes(p.Path("check.txt").read_bytes()); sys.exit(23)'
```

3. Expect separate stdout and stderr, exit 23, `result.state=completed`,
   matching job and attempt IDs, `result.child_started=true` and the declared
   artifact with the original revision and content ID. Verify the file hash
   against the selected Git blob. Confirm the scope is gone and the original
   checkout unchanged. Check that scheduling logs contain no command text,
   paths, file contents or output.
4. With a new job ID and result file, request 5 GiB against the 4 GiB
   enrollment. Expect `failed`, exit 64 and no child. For another independent
   job, declare no artifacts and interrupt a short sleep. Check the worker's
   scope, guard and accounting records before any further action. Stop on
   unexpected output, identity mismatch, uncertain cleanup or pressure.
5. Retain only the evidence required by the operator. Dispose of test
   requests and artifacts per local policy. Keep unresolved ledger records.
   To roll back, stop submissions, drain the worker, reconcile outstanding
   jobs and resume direct local `run-check` calls.

## Protocol and failure handling

The [job specification](jobs.md) requires explicit job and attempt IDs here.
Omitted or automatic class resolves to normal. The controller uses the
[workspace](workspace.md) allowlist and limits. Only the optional `changes`
list opts in to selected uncommitted bytes. The operator checks the chosen
inputs for credentials before submission. Source and declared artifacts
stay in the authenticated channel. Standard input is closed for the child.
Interactive modes are rejected before dispatch.

Each frame has one tag byte and a big-endian four-byte length. A single
`Q` JSON request is limited to 12 MiB. The worker multiplexes binary `O`
and `E` chunks up to 32 KiB, with at most one outstanding application
chunk while the consumer is slow. A final `R` JSON result is limited to
4 MiB. Control EOF requests cancellation even under output backpressure.
The worker signals its wrapper. The existing guard handles surviving
descendants. Transfer interruption or a missing SSH exit acknowledgement
leaves the controller uncertain. SSH diagnostics are kept out of child streams.

The result contains `worker_id`, `content_id`, the [worker result](workers.md)
under `result` and verified `artifacts.manifest` and `artifacts.payloads` in
base64. No returned path is written automatically. A null `artifacts` on
completion means collection failed. Check this separately from the child
exit. A confirmed child returning 75 is completed. A scheduler deferral
returns 75 with `child_started=false`. Unconfirmed execution returns 70 with
state `unknown` when a result can be written. Treat any missing or incomplete
result the same way.

Use a single controller authority. Its `controller.sqlite` and the worker's
`worker.sqlite` live in each account's private local state directory
`~/.local/state/os-run-check/`. Each claims a job ID once. A lost connection,
expired running lease or unverified cleanup never authorizes another start.
Recover such attempts with the worker's scope and terminal records. There
is no automatic remote reconciliation service or cross-controller exclusion.
After disconnect the local outcome can stay unknown even when the worker
finishes normally. No test in `test_remote_check.py` contacts an actual host.
