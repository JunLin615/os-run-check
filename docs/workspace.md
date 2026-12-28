# Pinned workspaces and declared artifacts

[workspace.py](../workspace.py) is a standard-library adapter for trusted workers.
It needs Git on the submitting machine. It never runs a command or contacts a
worker itself. A caller can build a bundle, transfer it over the enrolled
transport, run in a fresh directory, and verify the response locally.

```python
import workspace

snapshot = workspace.build_snapshot(
    repo, revision,             # repository root and full lowercase commit ID
    inputs=["src/check.py", "src/sample.json"],
    changes=["src/check.py"],  # optional working-tree bytes for this file
    cwd="src", dependency="py311-lock-42",
)
paths = workspace.validate_paths(["out/summary.json"])
identity = dict(job_id="job1", attempt_id="attempt1", snapshot=snapshot)
with workspace.stage(snapshot, dependency=installed_environment) as cwd:
    # Run the accepted foreground command with cwd and the declared environment.
    result = workspace.collect_artifacts(cwd, paths, **identity)

# Verify with the submitter's original identity, snapshot and paths.
artifacts = workspace.validate_artifacts(result, paths, **identity)
```

## Choosing the exact inputs

Supply a nonempty list of individual, repository-relative files. The default
reads their raw Git blobs at the specified commit, independent of later edits
or branch movements. There is no checkout, clean filter, lazy fetch or
recursive copy. Missing blobs, Git LFS pointers, submodules and symlink entries
are unsupported. A non-root working directory must contain a selected input.

For a work in progress, explicitly list a subset of the inputs in `changes`.
This requires HEAD at the chosen commit. Each selected file replaces its
entire blob with working-tree bytes, including any local newline conversion.
The working copy wins over staged bytes. Only tracked, ordinary files with
a single resolved index entry and the original executable mode are supported.
Missing files, conflicted entries, new paths and deletions fail. Other files
still come from the commit. Capture detects changes to a file's identity,
size or timestamps during its read. Capture across several files is
sequential. Coordinate multi-file edits before taking a snapshot if they
must represent one atomic change.

A version 1 snapshot contains `revision`, `cwd`, `dependency`, a sorted
`files` list of `path`, Git `mode` and base64 `data`, and a SHA-256
`content_id` over the compact key-sorted JSON of all fields except the ID.
A different working copy, environment or working directory changes the ID.
Keep the original snapshot for response validation. The worker must resolve
an installed environment and supply its own matching ID to `stage`. An
environment ID should pin the interpreter, dependencies and build settings.
No dependency installation occurs here.

## Limits, ownership and cleanup

- Per transfer allow 128 files, 8 MiB total raw source or 2 MiB total raw
  artifacts. Bound the JSON frame before decoding, allowing for base64 and
  metadata. For compact JSON, 12 MiB for source and 4 MiB for artifacts
  suffice. Bound temporary command output separately on the worker.
- Use slash-separated relative names up to 240 characters with letters,
  numbers, underscores, hyphens and periods. No traversal, absolute names,
  wildcards, case-insensitive duplicates or directory/file conflicts.
  Explicit selection excludes unrelated files by default. Additional
  filename checks reject common credential files, local caches and host
  configuration. Review the selection for sensitive contents.
- The worker account owns a fresh temporary root per attempt. Choose a
  private base outside the original checkout. There is no shared source
  cache or cache lock. Stale directories are ignored. Installed dependency
  environments are managed separately and must stay immutable during use.
  After the supervised process and descendants exit, leaving the context
  removes the root even on exceptions or an interrupted transfer. After
  abrupt worker death, reconcile ownership before removing abandoned roots.
- Collect only explicit files relative to the staged working directory.
  Missing, linked and oversized files fail collection. The result carries
  a version 1 manifest binding job, attempt, revision and content ID to
  each artifact's name, raw byte count and SHA-256. The separate
  `payloads` mapping contains base64 bytes. Validate the exact selection
  and all hashes before consuming bytes. No writeback to the checkout is
  performed.
- Use an authenticated transport and trusted commands. The temporary
  directory separates attempts within the same account. Keep snapshots,
  artifact manifests, paths, command data and transfer errors out of
  scheduling telemetry.

Run `python3 -B -m unittest -q test_workspace` for synthetic Git, concurrent
staging, stale data, transfer interruption and result integrity checks.
