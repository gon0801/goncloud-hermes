"""Execute one H1 command from OpenSSH using a fixed operator config file."""

from __future__ import annotations

import argparse
import datetime as dt
import functools
import json
import os
import stat
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from backup_archive import rules_for_family, unique_json
from backup_h1 import DEFAULT_MAX_TAR, build_codec
from backup_storage import CoverageDirectory, validate_consumers
from receiver.ingress import Config, serve


def load_config(path):
    status = path.lstat()
    if (
        not stat.S_ISREG(status.st_mode) or path.resolve() != path
        or status.st_size > 16_384
        or (os.name != "nt" and (status.st_uid not in (0, os.geteuid()) or status.st_mode & 0o022))
    ):
        raise ValueError("config H1")
    values = json.loads(path.read_bytes(), object_pairs_hook=unique_json)
    if not isinstance(values, dict):
        raise ValueError("config H1")
    allowed = {
        "origin", "family", "consume", "private", "zone", "zstd",
        "codec_memory_mib", "codec_input_limit",
        "max_tar", "max_patch", "min_free", "seconds",
        "consumers", "coverage_dir",
    }
    if values.keys() - allowed:
        raise ValueError("config H1")
    max_tar = values.get("max_tar", DEFAULT_MAX_TAR)
    if type(max_tar) is not int or max_tar <= 0:
        raise ValueError("config H1")
    program = values.pop("zstd")
    codec_memory_mib = values.pop("codec_memory_mib", None)
    codec_input_limit = values.pop("codec_input_limit", None)
    values["codec"] = build_codec(
        program, max_tar=max_tar, memory_mib=codec_memory_mib, input_limit=codec_input_limit,
    )
    consume = Path(values["consume"])
    private = Path(values["private"])
    values["consume"] = consume
    values["private"] = private
    zone = values.pop("zone")
    values["zone"] = dt.timezone.utc if zone == "UTC" else ZoneInfo(zone)
    now = functools.partial(dt.datetime.now, dt.timezone.utc)
    consumers_raw = values.pop("consumers", None)
    coverage_raw = values.pop("coverage_dir", None)
    if (consumers_raw is None) != (coverage_raw is None):
        raise ValueError("config H1")
    if coverage_raw is not None:
        if not isinstance(coverage_raw, str) or not coverage_raw:
            raise ValueError("config H1")
        coverage_dir = Path(coverage_raw)
        if (
            not coverage_dir.is_absolute()
            or coverage_dir.is_relative_to(consume) or consume.is_relative_to(coverage_dir)
            or coverage_dir.is_relative_to(private) or private.is_relative_to(coverage_dir)
        ):
            raise ValueError("config H1")
        consumers = validate_consumers(consumers_raw)
        authority = CoverageDirectory(
            coverage_dir, values["origin"], values["family"], consumers,
            max_tar=max_tar, now=now,
        )
        values["consumers"] = consumers
        values["protect"] = authority.protect_ingress
    # Recovery from process death alone is intentionally confined to the lab
    # adapter, which passes an in-process Config. JSON is for real ingress.
    return Config(now=now, rules=rules_for_family(values["family"]), **values)


def _binary_streams():
    if os.name == "nt":
        import msvcrt

        for fd in (0, 1):
            msvcrt.setmode(fd, os.O_BINARY)

    def write(data):
        while data:
            size = os.write(1, data)
            if size <= 0:
                raise BrokenPipeError
            data = data[size:]

    return functools.partial(os.read, 0), write


def main(argv=None, *, config=None, environ=None):
    read, write = _binary_streams()
    if config is None:
        parser = argparse.ArgumentParser()
        parser.add_argument("--config", type=Path, required=True)
        try:
            config = load_config(parser.parse_args(argv).config)
        except (OSError, ValueError, TypeError, KeyError):
            write(b"ERR IO\n")
            return 1
    environment = os.environ if environ is None else environ
    return serve(config, environment.get("SSH_ORIGINAL_COMMAND", ""), read, write)


if __name__ == "__main__":
    raise SystemExit(main())
