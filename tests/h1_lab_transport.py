"""Counted local pipe transport to the real forced entry, with no SSH service."""

import contextlib
import datetime as dt
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from backup_h1 import DEFAULT_MAX_PATCH, DEFAULT_MAX_TAR, build_codec, write_all
from backup_storage import Coverage, SourcePin
from receiver import forced_entry
from receiver.ingress import Config


def binary():
    if os.name == "nt":
        import msvcrt

        for fd in (0, 1):
            msvcrt.setmode(fd, os.O_BINARY)


def read_exact(size):
    result = bytearray()
    while len(result) < size:
        data = os.read(0, size - len(result))
        if not data:
            raise EOFError
        result.extend(data)
    return bytes(result)


def receiver(values, config_path):
    binary()
    length = int.from_bytes(read_exact(2), "big")
    command = read_exact(length).decode("ascii")
    private = Path(values["private"])

    @contextlib.contextmanager
    def protect(request, snapshots, budget):
        # This synthetic fixture is its own observer. No real backend is modeled.
        if not values.get("protected"):
            from backup_h1 import Fault
            raise Fault("HOLD")
        sources = tuple(
            SourcePin(consumer, snapshot.date, snapshot.sha, f"lab-pin-{consumer}")
            for consumer in ("lab-one", "lab-two") for snapshot in snapshots
            if consumer not in values.get("unprotected", [])
        )
        yield Coverage(pins=sources)

    def checkpoint(phase):
        if phase == values.get("crash"):
            marker = config_path.with_name(f"crashed-{phase}")
            try:
                marker.touch(exist_ok=False)
            except FileExistsError:
                return
            os._exit(71)

    executable = values.get("zstd")
    max_tar = values.get("max_tar", DEFAULT_MAX_TAR)
    config = Config(
        origin="lab-origin", family="hermes", consume=Path(values["consume"]),
        private=private, zone=dt.timezone.utc, now=lambda: dt.datetime.fromisoformat(values["now"]),
        codec=build_codec(
            executable, max_tar=max_tar,
            memory_mib=values.get("codec_memory_mib"),
            input_limit=values.get("codec_input_limit"),
        ),
        min_free=values.get("min_free", 0), seconds=values.get("seconds", 25),
        max_tar=max_tar, max_patch=values.get("max_patch", DEFAULT_MAX_PATCH),
        protect=protect, consumers=("lab-one", "lab-two"), checkpoint=checkpoint, process_only_lab=True,
    )
    return forced_entry.main(config=config, environ={"SSH_ORIGINAL_COMMAND": command})


def bridge(config_path, values, command):
    binary()
    data = command.encode("ascii")
    frame = len(data).to_bytes(2, "big") + data
    counts = {"command": len(frame), "body": 0, "reply_generated": 0, "reply": 0}
    with subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "entry", str(config_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0,
    ) as peer:
        write_all(peer.stdin, frame)

        def forward():
            try:
                with peer.stdin:
                    while block := os.read(0, 1 << 20):
                        remaining = memoryview(block)
                        while remaining:
                            count = peer.stdin.write(remaining)
                            if count is None or count <= 0:
                                raise BrokenPipeError
                            counts["body"] += count
                            remaining = remaining[count:]
            except OSError:
                pass

        writer = threading.Thread(target=forward, daemon=True)
        writer.start()
        for line in peer.stdout:
            counts["reply_generated"] += len(line)
            dropping = values.get("drop_ack") and line.startswith(b"ACK ") and " QUERY " not in command
            if not dropping:
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
                counts["reply"] += len(line)
            counts["status"] = line.partition(b" ")[0].strip().decode("ascii")
        code = peer.wait()
        writer.join(timeout=0.2)
    counts["verb"] = command.split(" ")[1]
    counts["exit"] = code
    with config_path.with_name("transport.jsonl").open("a", encoding="ascii") as log:
        log.write(json.dumps(counts) + "\n")
    return code


if __name__ == "__main__":
    role, config, *args = sys.argv[1:]
    path = Path(config)
    values = json.loads(path.read_text(encoding="utf-8"))
    raise SystemExit(receiver(values, path) if role == "entry" else bridge(path, values, args[0]))
