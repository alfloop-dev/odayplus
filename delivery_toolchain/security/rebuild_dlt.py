#!/usr/bin/env -S uv run --script
# /// script
# requires-python = "==3.12.14"
# dependencies = [
#   "hatchling==1.32.4", "wheel==0.48.0", "packaging==26.4",
#   "pathspec==1.1.1", "pluggy==1.6.0", "tomlkit==0.15.3",
#   "trove-classifiers==2026.9.21.13",
# ]
# ///
"""Rebuild/check the Apache-2.0 dlt packaging-only build; never used at runtime.

Run: TMPDIR=<scratch> uv run --script delivery_toolchain/security/rebuild_dlt.py --work-dir <scratch>
Downloads only the two hash-pinned official PyPI release files, verifies before
unpacking, builds twice and checks every member against the official wheel.
By default also checks the bundled wheel; --output PATH writes the verified build.
All temporary directories are created under --work-dir. No package is published.
Remove this adjustment and the local uv sources when an official drop-in release
passes the same install, audit and raw-loader/replay checks. Do not use PR #4763.
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

VERSION = "1.31.0"
BUILD = "1oday1"
SDIST_SHA = "3919c1223170175cc9365514223c68048cb8c42a38ea32bb291fb99bdd7d62bd"
REFERENCE_SHA = "4264984207bc0ebd8e5bd3b55104db863b590e4e86ff32b8c8e00ae11c32aee3"
OUTPUT_SHA = "6bd3c542f11d4df4023822756484af2a0ec20c29fd19d4e15121cfc815bf9a3a"
WHEEL_NAME = "dlt-1.31.0-1oday1-py3-none-any.whl"
DIST_INFO = "dlt-1.31.0.dist-info/"
NOTICE = DIST_INFO + "extra_metadata/ODAY-BUILD.txt"
SOURCE_DATE_EPOCH = "1580601600"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def members(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        require(len(names) == len(set(names)), "duplicate wheel members")
        return {name: archive.read(name) for name in names}


def check_wheel(reference: Path, candidate: Path) -> None:
    require(sha(reference) == REFERENCE_SHA, "reference SHA mismatch")
    require(sha(candidate) == OUTPUT_SHA, "output SHA mismatch")
    upstream, built = members(reference), members(candidate)
    require(set(built) == set(upstream) | {NOTICE}, "unexpected wheel filename set")
    runtime = {name for name in upstream if name.startswith("dlt/")}
    require(len(runtime) == 613, "unexpected upstream payload count")
    exceptions = {DIST_INFO + name for name in ("RECORD", "WHEEL", "METADATA")}
    for name, data in upstream.items():
        if name not in exceptions:
            require(built[name] == data, f"changed upstream member: {name}")
    metadata_name = DIST_INFO + "METADATA"
    lines = upstream[metadata_name].splitlines(keepends=True)
    removed = [line for line in lines if line.startswith(b"Requires-Dist: orjson")]
    require(len(removed) == 3, "expected exactly three orjson requirements")
    require(
        built[metadata_name] == b"".join(line for line in lines if line not in removed),
        "unexpected METADATA change",
    )
    wheel_name = DIST_INFO + "WHEEL"
    require(
        built[wheel_name] == upstream[wheel_name] + b"Build: 1oday1\n\n",
        "unexpected WHEEL change",
    )
    require(b"Apache License" in built[DIST_INFO + "licenses/LICENSE.txt"], "missing license")
    record_name = DIST_INFO + "RECORD"
    rows = list(csv.reader(io.StringIO(built[record_name].decode())))
    require(len(rows) == len(built), "unexpected RECORD length")
    require({row[0] for row in rows} == set(built), "incomplete RECORD")
    for name, digest, size in rows:
        if name == record_name:
            require((digest, size) == ("", ""), "RECORD self-hash must be empty")
        else:
            expected = base64.urlsafe_b64encode(hashlib.sha256(built[name]).digest()).rstrip(b"=")
            require(digest == "sha256=" + expected.decode(), f"bad RECORD hash: {name}")
            require(size == str(len(built[name])), f"bad RECORD size: {name}")


def fetch_release(work: Path) -> tuple[Path, Path]:
    with urllib.request.urlopen("https://pypi.org/pypi/dlt/1.31.0/json", timeout=60) as response:
        release = json.load(response)
    result = []
    for filename, digest in (
        ("dlt-1.31.0.tar.gz", SDIST_SHA),
        ("dlt-1.31.0-py3-none-any.whl", REFERENCE_SHA),
    ):
        entries = [item for item in release["urls"] if item["filename"] == filename]
        require(len(entries) == 1, f"missing/ambiguous official artifact: {filename}")
        item = entries[0]
        require(not item["yanked"] and item["digests"]["sha256"] == digest, "release mismatch")
        require(item["url"].startswith("https://files.pythonhosted.org/"), "unofficial source")
        target = work / filename
        with urllib.request.urlopen(item["url"], timeout=60) as response:
            target.write_bytes(response.read())
        require(sha(target) == digest, f"download SHA mismatch: {filename}")
        result.append(target)
    return result[0], result[1]


def build(sdist: Path, reference: Path, work: Path) -> Path:
    require(sha(sdist) == SDIST_SHA and sha(reference) == REFERENCE_SHA, "input SHA mismatch")
    with tarfile.open(sdist) as archive:
        archive.extractall(work, filter="data")
    root = work / "dlt-1.31.0"
    project = root / "pyproject.toml"
    lines = project.read_text().splitlines(keepends=True)
    removed = [line for line in lines if line.lstrip().startswith('"orjson>')]
    require(len(removed) == 3, "expected exactly three source declarations")
    project.write_text("".join(line for line in lines if line not in removed) + '''
[tool.hatch.build.targets.wheel.extra-metadata]
"ODAY-BUILD.txt" = "ODAY-BUILD.txt"
''')
    (root / "ODAY-BUILD.txt").write_text(
        f"""ODay+ local packaging build 1oday1 of Apache-2.0 dlt 1.31.0
Source https://pypi.org/project/dlt/1.31.0/ (sdist SHA-256 {sha(sdist)})
ODay+ modified pyproject.toml to omit these dependencies for the upstream simplejson backend
{''.join(removed)}
No dlt runtime file changes. Official reference wheel SHA-256 {sha(reference)}
"""
    )
    env = {**os.environ, "SOURCE_DATE_EPOCH": SOURCE_DATE_EPOCH}
    subprocess.run([sys.executable, "-m", "hatchling", "build", "-t", "wheel"], cwd=root, env=env, check=True)
    subprocess.run(
        [sys.executable, "-m", "wheel", "tags", "--build", BUILD, "dist/" + reference.name],
        cwd=root, env=env, check=True,
    )
    artifact = root / "dist" / WHEEL_NAME
    check_wheel(reference, artifact)
    return artifact


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="dlt-rebuild-", dir=args.work_dir) as temporary:
        work = Path(temporary)
        sdist, reference = fetch_release(work)
        outputs = []
        for number in range(2):
            target = work / str(number)
            target.mkdir()
            outputs.append(build(sdist, reference, target))
        require(outputs[0].read_bytes() == outputs[1].read_bytes(), "non-reproducible build")
        if args.output:
            shutil.copyfile(outputs[0], args.output)
        else:
            check_wheel(reference, Path(__file__).resolve().parents[2] / "infra/vendor/dlt" / WHEEL_NAME)
        print(f"PASS: two reproducible builds; 613 identical runtime files; SHA256 {OUTPUT_SHA}")


if __name__ == "__main__":
    main()
