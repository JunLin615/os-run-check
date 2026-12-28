# Contributing to OS Run Check

Each proposed change should explain one scheduling or execution problem. A short reproduction with synthetic inputs is usually enough. Keep commands, code and documentation in English.

## Where to make a change

| Area | Entry points |
| --- | --- |
| Command environment | [run-check](run-check) |
| Classification and resource requests | `classify`, `demand`, `memory_profile` |
| Queue and team fairness | `ticket`, `requests`, `rank`, `ordered`, `select` |
| CPU, memory and slot limits | `cpu_target`, `capacity`, `memory_mode`, `elastic`, `budget` |
| Scope creation and telemetry | `admission`, `launch`, `spawn`, `watch` |
| Cleanup and sustained memory stalls | `guard`, `stalled`, `watch_reason` |

The Python functions live in [check_pool.py](check_pool.py). The [policy guide](docs/algorithm.md) explains how they fit together.

## Checks

The default suite runs on Linux with only the Python standard library. It uses temporary directories and synthetic pressure samples.

```bash
python3 -B -m unittest -q test_check_pool
```

For an algorithm change, include a small case that exercises the relevant branch. Useful inputs include waiting times on both sides of the aging threshold, a team without an active worker, an exact memory request and memory pressure that clears after one sample.

For changes to systemd supervision, an optional integration suite is available on idle Linux hosts with a user manager. Run it directly from the checkout.

```bash
python3 -B smoke_live.py -v
```

It uses real temporary scopes, writes local measurement events and stops its own disposable launcher to exercise orphan cleanup. It never needs root. If the host lacks delegated controllers, report what could be verified offline.

## Boundaries

- Keep one foreground command per invocation. Preserve arguments, working directory and command results.
- Respect exact memory requests. A waiting request must keep its original age. Avoid changing the memory limit of a running scope.
- Keep live state separate from the checkout. Use only the dedicated user slice and units created by this tool.
- Avoid logging raw arguments, environment values, paths or command output. Use made-up team names and synthetic samples in issues and examples.
- Describe the effects of decision or log format changes in the guide and include relevant checks in the pull request.
