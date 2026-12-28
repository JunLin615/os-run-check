"""A bounded, binary, foreground stream over one authenticated SSH channel."""

import json
import os
from pathlib import Path
import re
import selectors
import signal
import struct
import subprocess
import time


MARKER = "os-run-check-v1"
CHUNK = 32 * 1024
LIMIT = {b"Q": 12 << 20, b"R": 4 << 20, b"O": CHUNK, b"E": CHUNK}
HEADER = struct.Struct("!cI")


def ssh_command(node):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", node["host"]):
        raise ValueError("invalid enrolled host")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", node["user"]) or node["user"] == "root":
        raise ValueError("invalid execution identity")
    for name in ("identity_file", "known_hosts"):
        path = node[name]
        if not re.fullmatch(r"/[a-zA-Z0-9_./-]+", path) or not Path(path).is_file():
            raise ValueError("missing enrollment file")
    # Only the fixed marker reaches the remote shell. No job text or source paths.
    return [
        "/usr/bin/ssh", "-F", "/dev/null", "-T", "-oBatchMode=yes",
        "-oIdentitiesOnly=yes", "-oIdentityAgent=none", "-oPreferredAuthentications=publickey",
        "-oClearAllForwardings=yes",
        "-oForwardAgent=no", "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no",
        "-oGlobalKnownHostsFile=/dev/null", "-oUserKnownHostsFile=" + node["known_hosts"],
        "-oConnectTimeout=10", "-oServerAliveInterval=10", "-oServerAliveCountMax=3",
        "-i", node["identity_file"], node["user"] + "@" + node["host"], MARKER,
    ]


def packet(tag, data):
    if not isinstance(data, bytes):
        data = json.dumps(data, separators=(",", ":"), allow_nan=False).encode()
    if not 0 < len(data) <= LIMIT[tag]:
        raise ValueError("frame exceeds protocol limits")
    return HEADER.pack(tag, len(data)) + data


def read_frame(stream, allowed):
    # BufferedReader.read(size) fills the frame unless the channel closes.
    header = stream.read(HEADER.size)
    if len(header) != HEADER.size:
        raise EOFError("incomplete header")
    tag, size = HEADER.unpack(header)
    if tag not in allowed or not 0 < size <= LIMIT[tag]:
        raise ValueError("invalid frame")
    data = stream.read(size)
    if len(data) != size:
        raise EOFError("incomplete frame")
    return tag, data


def receive(stream, stdout, stderr):
    outputs = {b"O": stdout, b"E": stderr}
    while True:
        tag, data = read_frame(stream, (b"O", b"E", b"R"))
        if tag == b"R":
            return json.loads(data)
        sink = outputs[tag]
        if sink.write(data) != len(data):
            raise OSError("short output write")
        sink.flush()


def exchange(node, request, stdout, stderr):
    payload = packet(b"Q", request)
    with subprocess.Popen(
        ssh_command(node), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True,
    ) as client:
        sent = False
        try:
            client.stdin.write(payload)
            client.stdin.flush()
            sent = True
            # Keep stdin open. Closing it requests cancellation on the worker.
            response = receive(client.stdout, stdout, stderr)
            if client.wait(timeout=10):
                raise OSError("unconfirmed SSH exit")
            return response
        finally:
            if not sent and client.poll() is None:
                client.kill()
            elif client.poll() is None:
                try:
                    client.stdin.close()
                    client.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    client.kill()


def pump(proc, control, output, renew, seconds):
    """Worker only. Stop reading pipes while a single output frame is pending."""
    until = time.monotonic() + seconds
    next_renew = time.monotonic() + 5
    pipes = {proc.stdout: b"O", proc.stderr: b"E"}
    pending = None
    with selectors.DefaultSelector() as sel:
        sel.register(control, selectors.EVENT_READ)
        for pipe in pipes:
            sel.register(pipe, selectors.EVENT_READ)
        while pipes or pending or proc.poll() is None:
            now = time.monotonic()
            if now >= until:
                raise TimeoutError("worker deadline exceeded")
            if now >= next_renew:
                renew()
                next_renew = now + 5
            for key, _ in sel.select(timeout=0.25):
                if key.fileobj is control:
                    raise EOFError("foreground caller disconnected")
                if key.fileobj is output:
                    # A pipe reported writable accepts at least PIPE_BUF bytes.
                    pending = pending[os.write(output.fileno(), pending[:4096]):]
                    if not pending:
                        sel.unregister(output)
                        for pipe in pipes:
                            sel.register(pipe, selectors.EVENT_READ)
                elif not pending:
                    pipe = key.fileobj
                    data = os.read(pipe.fileno(), CHUNK)
                    if not data:
                        sel.unregister(pipe)
                        del pipes[pipe]
                    else:
                        pending = memoryview(packet(pipes[pipe], data))
                        for pipe in pipes:
                            sel.unregister(pipe)
                        sel.register(output, selectors.EVENT_WRITE)
    return proc.wait()


def supervise(argv, cwd, env, control, output, renew, cancel, seconds):
    with subprocess.Popen(
        argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True,
    ) as proc:
        try:
            return pump(proc, control, output, renew, seconds)
        except BaseException:
            try:
                cancel()
            finally:
                if proc.poll() is None:
                    # The wrapper's own systemd guard handles surviving descendants.
                    try:
                        proc.send_signal(signal.SIGINT)
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            raise
