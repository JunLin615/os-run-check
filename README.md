# OS Run Check

**Share one Linux machine across parallel coding agents.** Prefix a test or build with `run-check`. The command stays in the foreground and keeps its working directory, arguments, standard streams and exit status. The scheduler decides when it can run and how much CPU and memory it can use.

A quick unit test can start while a large simulation is queued. Each job runs in its own systemd scope. A shared user slice caps the total load, and a short-lived guard cleans up processes left behind by an interrupted agent.

## Try it

Use a Linux login with a running systemd user manager, cgroup v2, delegated CPU, memory and PID controllers, and kernel pressure stall information (PSI). You need Bash, GNU coreutils, `/usr/bin/python3` (3.10 or newer), `systemctl` and `systemd-run`. The Python code uses the standard library.

```bash
git clone https://github.com/JunLin615/os-run-check.git
cd os-run-check
./run-check --status
./run-check python3 -m unittest -q test_check_pool
```

The status command reads the host without starting a service. The first scheduled command creates the runtime slice. The scheduler requires working resource controls and exits if it cannot enforce them. There is no root install or persistent scheduler daemon.

To use it from other worktrees, keep the checkout in place and link the wrapper into a directory on your PATH.

```bash
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/run-check" "$HOME/.local/bin/run-check"
```

## Use it from several agents

Give each agent the same instruction to run its local checks through this wrapper. All callers under the same Linux user share the queue across worktrees. Team labels are optional. Choose short, non-sensitive labels for groups that should take turns.

```bash
# A focused test, classified automatically
OS_CHECK_TEAM=engine run-check python3 -m pytest tests/test_focus.py::test_center

# A small check hidden inside a script
OS_CHECK_TEAM=tools OS_CHECK_CLASS=light run-check ./check-format.sh

# A calculation with a known working set on a host with enough memory
OS_CHECK_TEAM=engine OS_CHECK_CLASS=heavy OS_CHECK_MEMORY_GIB=6 run-check python3 trace.py
```

| Setting | Default | Effect |
| --- | --- | --- |
| `OS_CHECK_CLASS` | `auto` | Choose `light`, `normal` or `heavy`. Auto inspects simple arguments, without interpreting shell scripts. |
| `OS_CHECK_MEMORY_GIB` | Flexible | Request an exact whole-GiB ceiling. The host-specific maximum is shown by `--status`, up to 20. Above 4 GiB a light job uses the regular lane. |
| `OS_CHECK_TEAM` | `default` | Share a scheduling identity. Use 1–24 lowercase letters, digits, hyphens or underscores, beginning with a letter or digit. |
| `OS_CHECK_PRIORITY` | `standard` | `joint` gives coordinated work a head start. Older requests age into the highest tier. |

Run one foreground command per invocation. Nesting is rejected. The wrapper sets common build and numerical thread counts to one, including OpenMP, BLAS and Rayon. A child can still create workers within its scope limits. Use this with trusted workloads sharing an account. Only commands launched through the wrapper participate.

## How much runs at once?

| Workload | Automatic memory request | Scheduling |
| --- | --- | --- |
| Light | 2 GiB | Separate lane, up to one CPU per job |
| Normal | 4–8 GiB | Four regular slots at low pressure, up to six normal jobs when resources allow |
| Heavy | 4–20 GiB | Regular lane, excluded from the two extra normal slots |

The pool has a **24 GiB ceiling, at most seven simultaneous jobs and a CPU quota of 1.5, 3 or 6 logical CPUs**. These are ceilings. The scheduler accounts for existing reservations, available host memory, process counts and pressure before each start. A 64 GiB development host normally keeps 16 GiB in reserve. Smaller hosts reserve a quarter of Linux-visible memory, rounded up to whole GiB. The automatic regular floor shrinks if the entire remaining host budget is below 4 GiB.

The [scheduling guide](docs/algorithm.md) covers the admission algorithm, timeouts, pressure thresholds and accounting. This public implementation carries forward the 5.1 policy used for OS Optics development. It uses a separate slice and state directory, replaces project-specific path matching with explicit team labels, and adapts the host reserve for smaller machines.

## Read the result

A queued light job waits up to 240 seconds. Other jobs wait up to 480 seconds. Execution has a 600-second timeout.

- **`run-check: deferred before launch` and exit 75** mean the command never started. Continue other work and retry later. A child can also return 75, so check the diagnostic or event log.
- **Exit 64** is used for invalid options and nested calls. **Exit 70** indicates a scheduler failure when accompanied by its diagnostic. The child can return these codes itself.
- **A timeout or a memory-stall stop** means the command ran. Check its logs and memory needs before retrying.

```bash
run-check --status
tail -n 4 "$HOME/.local/state/os-run-check/peaks.jsonl"
```

The JSON Lines log records queue waits, actual limits, CPU time, memory peaks and exit codes. It omits command arguments, paths and output. Team labels are visible in the log and unit names. Each invocation shares a `scope` identifier across its events.

## Develop

```bash
# Offline policy and queue tests. No live systemd manager needed.
python3 -B -m unittest -q test_check_pool

# Optional Linux integration checks. Use an idle test account.
python3 -B smoke_live.py -v
```

The live tests check real cgroup limits, standard streams, return codes, six concurrent submissions and orphan cleanup. One test deliberately terminates its own disposable wrapper. Run it directly, outside `run-check`.

[Contributing](CONTRIBUTING.md) · [MIT license](LICENSE)
