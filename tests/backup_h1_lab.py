"""Reproducible synthetic H1 exercise. Run with an explicit scratch root."""

import argparse
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import random
import sqlite3
import sys
import tarfile
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(ROOT / "tests")]

from backup_support import run_main, write
from backup_h1 import DEFAULT_MAX_TAR, build_codec
from test_backup_h1 import A, B, DAY_A, DAY_B, Lab
import restore_hermes_check

C = B + dt.timedelta(days=1)
DAY_C = C.strftime("%Y%m%d")

HOME_FILES = {
    ".env", "auth.json", "backup-key/id_ed25519", "config.yaml", "cron/jobs.json",
    "profiles/claw/.env", "profiles/claw/config.yaml", "profiles/claw/cron/jobs.json",
    "profiles/claw/memories/MEMORY.md", "profiles/claw/scripts/backup-claw.sh",
    "profiles/scout/config.yaml", "subscription-router.env",
    "runtime/provider-plugins/canonical/data", "runtime/provider-plugins/neighbor/data",
    "runtime/provider-plugins/owned-file", "runtime/provider-plugins/unswept/data",
    "profiles/claw/runtime/provider-plugins/owned-synthetic/data",
    "skills/owned-synthetic/data", "fixture/large.bin", "fixture/change.bin",
}
USER_FILES = {
    ".claude.json", ".claude/.credentials.json", ".codex/auth.json",
    ".config/opencode/opencode.json",
}
DB_PATHS = {"home/kanban.db", "home/profiles/claw/state.db"}


def sha(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def fixture(lab, size_mib=128):
    seed = random.Random(94171)
    data = lab.home / "fixture"
    data.mkdir()
    with (data / "large.bin").open("xb") as blob:
        for _ in range(size_mib):
            blob.write(seed.randbytes(1 << 20))
    (data / "change.bin").write_bytes(seed.randbytes(256 << 10))
    write(data / "remove.txt", "synthetic A")
    for name in HOME_FILES:
        if "provider-plugins/" in name or name.startswith("skills/"):
            write(lab.home / name, "independent synthetic data")
    write(lab.home / "runtime/provider-plugins/owned-synthetic/owner.lock")
    write(lab.home / "runtime/provider-plugins/owned-synthetic/temporary", "synthetic")


def mutate(lab, writer, version="B"):
    data = lab.home / "fixture"
    offset = (64 << 10) if version == "B" else (128 << 10)
    with (data / "change.bin").open("r+b") as handle:
        handle.seek(offset)
        block = handle.read(64 << 10)
        handle.seek(offset)
        handle.write(bytes(value ^ 255 for value in block))
    if version == "B":
        (data / "remove.txt").unlink()
        write(data / "add.txt", "synthetic B")
        writer.execute("INSERT INTO t VALUES ('synthetic B confirmed in WAL')")
    else:
        write(data / "add_c.txt", "synthetic C")
        writer.execute("INSERT INTO t VALUES ('synthetic C confirmed in WAL')")
    writer.commit()


def oracle(lab, version):
    extras = {"A": {"fixture/remove.txt"}, "B": {"fixture/add.txt"}, "C": {"fixture/add.txt", "fixture/add_c.txt"}}
    hashes = {f"home/{name}": sha(lab.home / name) for name in HOME_FILES | extras[version]}
    hashes.update({f"user/{name}": sha(lab.user / name) for name in USER_FILES})
    rows = ["uno"]
    if version in ("B", "C"):
        rows.append("synthetic B confirmed in WAL")
    if version == "C":
        rows.append("synthetic C confirmed in WAL")
    return hashes, {"home/kanban.db": ["uno"], "home/profiles/claw/state.db": rows}


def run_capture(lab, mode, instant, source_fingerprints, *, max_tar=DEFAULT_MAX_TAR):
    config = replace(lab.config(mode, instant, max_tar=max_tar), budget=600)

    def transport(command):
        verb, date = command.split(" ")[1:3]
        if verb != "QUERY":
            pending = lab.pending()
            state = lab.home.parent / f".{lab.home.name}-h1/frozen"
            archive = state / pending["token"] / "archive.tar"
            digest = sha(archive)
            assert command.split(" ")[3] == digest == pending["sha"]
            source_fingerprints[f"{mode} {date}"] = digest
        return lab.transport(command)

    return run_main(replace(config, h1=replace(config.h1, transport=transport)))


def restore(final, target, expected, source_sha):
    target.mkdir()
    workdir = target / "drill"
    workdir.mkdir()
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        assert restore_hermes_check.main([str(final), "--workdir", str(workdir)]) == 0
    inventory, database_rows = expected
    assert sha(final) == source_sha
    check = target / "oracle"
    check.mkdir()
    restore_hermes_check.extract(final, check)
    actual = {item.relative_to(check).as_posix() for item in check.rglob("*") if item.is_file()}
    assert actual == inventory.keys() | database_rows.keys() | {"manifest.json"}
    for name, digest in inventory.items():
        assert sha(check / name) == digest
    for name, rows in database_rows.items():
        with contextlib.closing(sqlite3.connect((check / name).as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert [row[0] for row in db.execute("SELECT v FROM t ORDER BY rowid")] == rows
    with tarfile.open(final, "r:") as archive:
        skipped = json.load(archive.extractfile("manifest.json"))["skipped"]
    assert any(item["path"] == "home/runtime/provider-plugins/owned-synthetic" for item in skipped)
    return {"drill": output.getvalue().strip(), "oracle_files": len(inventory),
            "sqlite": len(database_rows), "tar_sha256": source_sha, "tar_size": final.stat().st_size}


def open_writer(lab):
    live = sqlite3.connect(lab.home / "profiles/claw/state.db")
    live.execute("PRAGMA journal_mode=wal")
    live.execute("PRAGMA wal_autocheckpoint=0")
    return live


def run(root, codec, size_mib=128):
    root.mkdir()
    max_tar = max(DEFAULT_MAX_TAR, (size_mib + 256) << 20)
    a = Lab(root / "abc", codec=codec)
    fixture(a, size_mib=size_mib)
    fingerprints = {}
    results = {
        "transport": "counted local pipes, two-byte command frame, lab-origin/hermes/lab-session",
        "network_ssh": "not measured", "host_loss": "not tested",
        "real_backends": "not tested",
    }
    with contextlib.closing(open_writer(a)) as writer:
        expected_a = oracle(a, "A")
        a.receiver(drop_ack=True, seconds=600, max_tar=max_tar)
        assert run_capture(a, "FULL", A, fingerprints, max_tar=max_tar) == (0, "")
        assert run_capture(a, "FULL", A, fingerprints, max_tar=max_tar) == (0, "")
        a.receiver(drop_ack=False, now=B)
        mutate(a, writer, "B")
        assert (a.home / "profiles/claw/state.db-wal").stat().st_size > 0
        expected_b = oracle(a, "B")
        result_b = run_capture(a, "DELTA", B, fingerprints, max_tar=max_tar)
        results["delta_b"] = {"exit": result_b[0], "summary": result_b[1].strip(), "codec_configured": bool(codec)}
        if codec is not None and result_b[0] == 0:
            results["restored_b_delta"] = restore(
                a.final(DAY_B), root / "restored-delta-b", expected_b, fingerprints[f"DELTA {DAY_B}"],
            )
            # Third consecutive date C: blocked when a consumer is lagging, admitted once protected.
            mutate(a, writer, "C")
            expected_c = oracle(a, "C")
            a.receiver(now=C, protected=True, unprotected=["lab-two"])
            hold_c = run_capture(a, "DELTA", C, fingerprints, max_tar=max_tar)
            assert hold_c == (1, "ERROR respaldo Hermes: HOLD\n"), hold_c
            assert not a.final(DAY_C).exists()
            a.receiver(now=C, protected=True, unprotected=[])
            result_c = run_capture(a, "DELTA", C, fingerprints, max_tar=max_tar)
            results["delta_c"] = {"exit": result_c[0], "summary": result_c[1].strip()}
            assert result_c == (0, ""), result_c
            results["restored_c_delta"] = restore(
                a.final(DAY_C), root / "restored-delta-c", expected_c, fingerprints[f"DELTA {DAY_C}"],
            )
        else:
            assert not a.final(DAY_B).exists()
    results["restored_a"] = restore(
        a.final(DAY_A), root / "restored-a", expected_a, fingerprints[f"FULL {DAY_A}"],
    )
    baseline = Lab(root / "baseline")
    fixture(baseline, size_mib=size_mib)
    baseline.receiver(now=B, seconds=600, max_tar=max_tar)
    with contextlib.closing(open_writer(baseline)) as writer:
        mutate(baseline, writer, "B")
        assert oracle(baseline, "B") == expected_b
        assert run_capture(baseline, "FULL", B, fingerprints, max_tar=max_tar) == (0, "")
    results["restored_b_full_baseline"] = restore(
        baseline.final(DAY_B), root / "restored-full-b", expected_b, fingerprints[f"FULL {DAY_B}"],
    )
    results["attempts_abc"] = a.calls()
    results["attempts_b_full"] = baseline.calls()
    results["fixture"] = {"unchanged_random_bytes": size_mib << 20, "changed_bytes": 64 << 10,
                          "file_additions": 1, "file_removals": 1, "wal_rows_added": 1}
    print(json.dumps(results, indent=2))
    return int(codec is not None and result_b[0] != 0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--zstd", type=Path)
    parser.add_argument("--size-mib", type=int, default=128)
    args = parser.parse_args()
    max_tar = max(DEFAULT_MAX_TAR, (args.size_mib + 256) << 20)
    codec = build_codec(args.zstd.resolve(), max_tar=max_tar) if args.zstd else None
    raise SystemExit(run(args.scratch.resolve(), codec, size_mib=args.size_mib))
