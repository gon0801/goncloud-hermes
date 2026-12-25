"""H1 wire grammar, bounded subprocess I/O and the zstd patch codec."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import math
import os
import queue
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

BLOCK = 1 << 20
CEILING = 20 << 30
DEFAULT_MAX_TAR = 1536 << 20
DEFAULT_MAX_PATCH = 256 << 20
MAX_CODEC_MEMORY_MIB = 2048
DEFAULT_CODEC_MEMORY_MIB = MAX_CODEC_MEMORY_MIB
DEFAULT_CODEC_INPUT_LIMIT = DEFAULT_MAX_TAR
SHA = r"[0-9a-f]{64}"
DAY = r"[0-9]{8}"
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", re.ASCII)
ERRORS = frozenset({
    "FORMAT", "DATE", "LIMIT", "CONFLICT", "DRIFT", "BASE", "BUSY", "TIME",
    "BODY", "HASH", "ARCHIVE", "CODEC", "SPACE", "HOLD", "IO",
})


class Fault(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def day(value):
    if not re.fullmatch(DAY, value):
        raise ValueError("fecha H1")
    return dt.date(int(value[:4]), int(value[4:6]), int(value[6:]))


@dataclass(frozen=True)
class Request:
    verb: str
    date: str
    sha: str
    size: int = 0
    base_day: str = ""
    base_sha: str = ""
    patch_size: int = 0

    @property
    def body_size(self):
        return self.patch_size if self.verb == "DELTA" else self.size

    def command(self):
        prefix = f"H1 {self.verb} {self.date} {self.sha}"
        if self.verb == "QUERY":
            return prefix
        prefix += f" {self.size}"
        if self.verb == "DELTA":
            return f"{prefix} {self.base_day} {self.base_sha} {self.patch_size}"
        return prefix


def parse(command):
    tokens = command.split(" ") if len(command) <= 192 and command.isascii() else ()
    if len(tokens) < 4 or tokens[0] != "H1":
        raise Fault("FORMAT")
    verb, date, sha = tokens[1:4]
    if len(tokens) != {"QUERY": 4, "FULL": 5, "DELTA": 8}.get(verb):
        raise Fault("FORMAT")
    if not re.fullmatch(SHA, sha):
        raise Fault("FORMAT")
    for n in tokens[4:5] + tokens[7:]:
        if not re.fullmatch(r"[1-9][0-9]{0,10}", n):
            raise Fault("FORMAT")
        if int(n) > CEILING:
            raise Fault("LIMIT")
    try:
        day(date)
        if verb == "DELTA":
            base, base_sha = tokens[5:7]
            if day(base) >= day(date) or not re.fullmatch(SHA, base_sha):
                raise ValueError
            return Request(verb, date, sha, int(tokens[4]), base, base_sha, int(tokens[7]))
    except ValueError:
        raise Fault("FORMAT") from None
    return Request(verb, date, sha, int(tokens[4]) if verb == "FULL" else 0)


def response(status, request):
    return f"{status} {request.date} {request.sha}\n".encode("ascii")


@dataclass(frozen=True)
class Budget:
    end: float
    clock: object = time.monotonic

    @classmethod
    def start(cls, seconds, clock=time.monotonic):
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("presupuesto H1")
        return cls(clock() + seconds, clock)

    def left(self):
        remaining = self.end - self.clock()
        if remaining <= 0:
            raise Fault("TIME")
        return remaining


class Job:
    """Run blocking pipe I/O without tying the protocol deadline to a peer."""

    def __init__(self, function, *args):
        self.result = queue.Queue(maxsize=1)

        def run():
            try:
                self.result.put((True, function(*args)))
            except Exception as error:
                self.result.put((False, error))

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def get(self, budget):
        try:
            success, value = self.result.get(timeout=budget.left())
        except queue.Empty:
            raise Fault("TIME") from None
        if not success:
            raise value
        return value


def write_all(stream, data):
    rest = memoryview(data)
    while rest:
        count = stream.write(rest)
        if count is None or count <= 0:
            raise BrokenPipeError
        rest = rest[count:]


def open_private(path):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    return os.fdopen(os.open(path, flags, 0o600), "wb")


def measure(handle, budget, limit=CEILING):
    digest = hashlib.sha256()
    size = 0
    while True:
        budget.left()
        block = handle.read(BLOCK)
        if not block:
            return size, digest.hexdigest()
        size += len(block)
        if size > limit:
            raise Fault("LIMIT")
        digest.update(block)


@contextlib.contextmanager
def process(argv, *, env=None, **options):
    child = subprocess.Popen(argv, bufsize=0, env=env, **options)
    try:
        yield child
    finally:
        if child.poll() is None:
            child.kill()
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            raise Fault("IO") from None
        finally:
            for stream in (child.stdin, child.stdout, child.stderr):
                if stream is not None:
                    stream.close()


@dataclass(frozen=True)
class Zstd:
    executable: Path
    memory_mib: int = DEFAULT_CODEC_MEMORY_MIB
    input_limit: int = DEFAULT_CODEC_INPUT_LIMIT

    def __post_init__(self):
        if (
            not self.executable.is_absolute()
            or type(self.memory_mib) is not int
            or type(self.input_limit) is not int
            or not 32 <= self.memory_mib <= MAX_CODEC_MEMORY_MIB
        ):
            raise ValueError("config codec")
        if not 0 < self.input_limit < (self.memory_mib << 20):
            raise ValueError("config codec")

    def apply(self, source, base, output, limit, budget, *, decode=False, base_fd=None):
        if source.stat().st_size > self.input_limit:
            raise Fault("LIMIT")
        inherited = {}
        if base_fd is not None:
            fd_dir = Path("/proc/self/fd") if Path("/proc/self/fd").is_dir() else Path("/dev/fd")
            base = fd_dir / str(base_fd)
            inherited["pass_fds"] = (base_fd,)
        if base.stat().st_size > self.input_limit:
            raise Fault("LIMIT")
        args = [
            str(self.executable), "-q", "-c", f"--memory={self.memory_mib}MB",
            f"--patch-from={base}", "-d" if decode else "--single-thread", "--", str(source),
        ]
        env = {key: value for key, value in os.environ.items() if not key.startswith("ZSTD_")}
        with process(
            args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, **inherited,
        ) as child:
            def save():
                total = 0
                with open_private(output) as target:
                    while True:
                        budget.left()
                        block = child.stdout.read(min(BLOCK, limit - total + 1))
                        if not block:
                            break
                        total += len(block)
                        if total > limit:
                            raise Fault("LIMIT")
                        target.write(block)
                    target.flush()
                    os.fsync(target.fileno())
                return total

            total = Job(save).get(budget)
            try:
                exitcode = child.wait(timeout=budget.left())
            except subprocess.TimeoutExpired:
                raise Fault("TIME") from None
            if exitcode:
                raise Fault("CODEC")
            budget.left()
        return total


def build_codec(program, *, max_tar, memory_mib=None, input_limit=None):
    if program is None:
        if memory_mib is not None or input_limit is not None:
            raise ValueError("config codec")
        return None
    if not isinstance(program, (str, Path)):
        raise ValueError("config codec")
    limit = max_tar if input_limit is None else input_limit
    if type(limit) is not int or limit <= 0 or limit > max_tar:
        raise ValueError("config codec")
    if memory_mib is None:
        window_log = max(9, (limit - 1).bit_length() - 20 + 1)
        memory_mib = min(MAX_CODEC_MEMORY_MIB, 1 << window_log)
    return Zstd(Path(program), memory_mib=memory_mib, input_limit=limit)
