"""Bounded source and artifact transfers for explicitly selected trusted workers."""

import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tempfile


SOURCE_LIMIT = 8 * 1024**2
ARTIFACT_LIMIT = 2 * 1024**2
FILE_LIMIT = 128
_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_ENVIRONMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_EXCLUDE = {
    ".git", ".hg", ".svn", ".ssh", ".aws", ".config", ".gnupg", ".docker",
    ".netrc", ".npmrc", ".pypirc", ".git-credentials", ".gitconfig", ".venv",
    ".cache", "__pycache__", "node_modules", "id_rsa", "id_ed25519", "id_dsa",
    "id_ecdsa", "credentials", "credentials.json", "secrets.json",
}


def _require(condition):
    if not condition:
        raise ValueError("invalid, missing or unsupported workspace input")


def _matches(regex, value):
    _require(isinstance(value, str) and regex.fullmatch(value))


def _path(name):
    # Portable relative names. No shell expansion, alternate streams or directory selection.
    _require(isinstance(name, str) and 0 < len(name) <= 240)
    for part in name.lower().split("/"):
        _require(re.fullmatch(r"[a-z0-9_.-]+", part) and not part.endswith("."))
        _require(part not in _EXCLUDE and not part.startswith(".env"))
        _require(not part.endswith((".key", ".pem", ".p12", ".pfx", ".pyc")))
        _require(not re.fullmatch(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", part))
    return name


def validate_paths(paths):
    """Validate and sort explicit file selections before dispatch or retrieval."""
    _require(isinstance(paths, (list, tuple)) and len(paths) <= FILE_LIMIT)
    names = sorted(_path(value) for value in paths)
    folded = {name.lower() for name in names}
    _require(len(folded) == len(names))
    _require(not any(str(p) in folded for name in folded for p in PurePosixPath(name).parents))
    return names


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _encode(data):
    return base64.b64encode(data).decode("ascii")


def _decode(encoded, remaining):
    _require(isinstance(encoded, str) and len(encoded) <= 4 * ((remaining + 2) // 3))
    raw = base64.b64decode(encoded, validate=True)
    _require(len(raw) <= remaining)
    return raw


def _git(repo, *args):
    # Never consult a caller's alternate index, work tree or replacement objects.
    git = shutil.which("git")
    _require(git)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0",
               GIT_ALLOW_PROTOCOL="")
    result = subprocess.run(
        [git, "--no-replace-objects", "--literal-pathspecs", "-C", str(repo), *args],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=15,
    )
    _require(result.returncode == 0)
    return result.stdout


def _single_entry(raw, name):
    # Both ls-tree and ls-files use NUL termination with -z.
    meta, sep, path = raw.partition(b"\t")
    _require(sep and path == name.encode() + b"\0")
    return meta.decode("ascii").split()


def _regular(path, kind):
    info = path.lstat()
    _require(kind(info.st_mode))
    _require(not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    return info


def _read_file(root, name, remaining, mode=None):
    path = root
    for part in name.split("/"):
        _regular(path, stat.S_ISDIR)
        path = path / part
    before = _regular(path, stat.S_ISREG)
    _require(before.st_nlink == 1 and before.st_size <= remaining)
    if mode and os.name == "posix":
        _require(bool(before.st_mode & stat.S_IXUSR) == (mode == "100755"))
    with path.open("rb") as stream:
        _require(os.path.samestat(before, os.fstat(stream.fileno())))
        data = stream.read(remaining + 1)
    after = _regular(path, stat.S_ISREG)
    _require(os.path.samestat(before, after) and before.st_size == len(data) == after.st_size)
    _require(before.st_mtime_ns == after.st_mtime_ns and before.st_ctime_ns == after.st_ctime_ns)
    return data


def _content_id(snapshot):
    body = {key: value for key, value in snapshot.items() if key != "content_id"}
    return _digest(json.dumps(body, sort_keys=True, separators=(",", ":")).encode())


def _header(revision, cwd, dependency):
    _matches(_COMMIT, revision)
    _matches(_ENVIRONMENT, dependency)
    if cwd != ".":
        _path(cwd)


def build_snapshot(repo, revision, *, inputs, dependency, cwd=".", changes=()):
    """Read selected Git blobs, optionally replacing named files with working-tree bytes."""
    _header(revision, cwd, dependency)
    names = validate_paths(inputs)
    overlays = set(validate_paths(changes))
    _require(names and overlays.issubset(names))
    _require(cwd == "." or any(name.startswith(cwd + "/") for name in names))
    repo = Path(repo)
    _require(_git(repo, "rev-parse", "--show-prefix").strip() == b"")
    _require(_git(repo, "rev-parse", "--verify", revision).strip() == revision.encode())
    _require(_git(repo, "cat-file", "-t", revision).strip() == b"commit")
    if overlays:
        _require(_git(repo, "rev-parse", "HEAD").strip() == revision.encode())
    remaining = SOURCE_LIMIT
    files = []
    for name in names:
        entry = _git(repo, "ls-tree", "-lz", revision, "--", name)
        mode, kind, oid, size = _single_entry(entry, name)
        _require(kind == "blob" and mode in ("100644", "100755"))
        if name in overlays:
            index = _git(repo, "ls-files", "--stage", "-z", "--", name)
            index_mode, _, stage_number = _single_entry(index, name)
            _require(index_mode == mode and stage_number == "0")
            data = _read_file(repo, name, remaining, mode)
        else:
            _require(int(size) <= remaining)
            data = _git(repo, "cat-file", "blob", oid)
            _require(len(data) == int(size))
        _require(not data.startswith(b"version https://git-lfs.github.com/spec/"))
        remaining -= len(data)
        files.append({"path": name, "mode": mode, "data": _encode(data)})
    snapshot = dict(version=1, revision=revision, cwd=cwd, dependency=dependency, files=files)
    snapshot["content_id"] = _content_id(snapshot)
    return snapshot


def _records(records, keys):
    _require(isinstance(records, list) and len(records) <= FILE_LIMIT)
    _require(all(isinstance(record, dict) and record.keys() == keys for record in records))
    return validate_paths([record["path"] for record in records])


@contextmanager
def stage(snapshot, *, dependency, base=None):
    """Validate a received snapshot and yield the working directory of a single attempt."""
    _require(isinstance(snapshot, dict) and snapshot.keys() == {
        "version", "revision", "cwd", "dependency", "files", "content_id",
    })
    _require(type(snapshot["version"]) is int and snapshot["version"] == 1)
    _header(snapshot["revision"], snapshot["cwd"], snapshot["dependency"])
    _require(snapshot["dependency"] == dependency)
    files = snapshot["files"]
    _require(_records(files, {"path", "mode", "data"}))
    remaining = SOURCE_LIMIT
    with tempfile.TemporaryDirectory(prefix="osrc-", dir=base) as directory:
        root = Path(directory).absolute()
        for item in files:
            path = root / item["path"]
            _require(item["mode"] in ("100644", "100755"))
            data = _decode(item["data"], remaining)
            remaining -= len(data)
            path.parent.mkdir(parents=True, exist_ok=True)
            mode = 0o700 if item["mode"] == "100755" else 0o600
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode), "wb") as out:
                out.write(data)
        _require(snapshot["content_id"] == _content_id(snapshot))
        cwd = root / snapshot["cwd"]
        _require(cwd.is_dir())
        yield cwd


def _identity(job_id, attempt_id, snapshot):
    _matches(_ID, job_id)
    _matches(_ID, attempt_id)
    _require(snapshot["content_id"] == _content_id(snapshot))
    return dict(version=1, job_id=job_id, attempt_id=attempt_id,
                content_id=snapshot["content_id"], revision=snapshot["revision"])


def collect_artifacts(cwd, paths, *, job_id, attempt_id, snapshot):
    """Read only declared, regular output files before the staging context exits."""
    manifest = _identity(job_id, attempt_id, snapshot)
    manifest["files"] = []
    payloads = {}
    remaining = ARTIFACT_LIMIT
    cwd = Path(cwd)
    for depth in range(len(Path(snapshot["cwd"]).parts)):
        _regular(cwd.parents[depth], stat.S_ISDIR)
    for name in validate_paths(paths):
        data = _read_file(cwd, name, remaining)
        remaining -= len(data)
        manifest["files"].append(dict(path=name, size=len(data), sha256=_digest(data)))
        payloads[name] = _encode(data)
    return dict(manifest=manifest, payloads=payloads)


def validate_artifacts(result, paths, *, job_id, attempt_id, snapshot):
    """Verify the returned manifest against local expectations and return name -> bytes."""
    expected = _identity(job_id, attempt_id, snapshot)
    _require(isinstance(result, dict) and result.keys() == {"manifest", "payloads"})
    manifest, payloads = result["manifest"], result["payloads"]
    _require(isinstance(manifest, dict) and isinstance(payloads, dict))
    _require(manifest.keys() == expected.keys() | {"files"})
    _require(type(manifest["version"]) is int)
    _require(all(manifest[key] == value for key, value in expected.items()))
    names = _records(manifest["files"], {"path", "size", "sha256"})
    _require(names == validate_paths(paths) and payloads.keys() == set(names))
    remaining = ARTIFACT_LIMIT
    verified = {}
    for record in manifest["files"]:
        data = _decode(payloads[record["path"]], remaining)
        remaining -= len(data)
        _require(type(record["size"]) is int and record["size"] == len(data))
        _require(record["sha256"] == _digest(data))
        verified[record["path"]] = data
    return verified
