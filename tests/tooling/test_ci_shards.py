"""Check CI command routing, partition coverage and real xdist reporting."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from delivery_toolchain.governance import verify_ci_shards as shards

ROOT = Path(__file__).resolve().parents[2]


def test_matrix_runs_lint_once_and_keeps_sql_supplements_on_one_runner():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    for lane, job, parts in (
        ("db", "product-db", [0, 1, 2]),
        ("unit", "product-lint-unit", ["lint", 0, 1, 2]),
    ):
        assert jobs[job]["strategy"] == {"fail-fast": False, "matrix": {"part": parts}}
        steps = {step.get("name"): step for step in jobs[job]["steps"]}
        (run,) = [
            step for step in steps.values() if step.get("env", {}).get("ODP_TEST_LANE") == lane
        ]
        assert run["env"]["PYTEST_PLUGINS"] == "delivery_toolchain.governance.ci_shards"
        assert run["env"]["ODP_TEST_PART"] == "${{ matrix.part }}"
        upload = steps[f"Record {lane} coverage and timings"]
        assert upload["with"]["name"] == "ci-partition-" + lane + "-${{ matrix.part }}"
        assert upload.get("if") == run.get("if")
        if lane == "unit":
            assert steps["Lint product code"]["if"] == "matrix.part == 'lint'"
            assert run["if"] == "matrix.part != 'lint'"
        else:
            step = steps["Test model admission and delete propagation against PostgreSQL"]
            assert step["if"] == "matrix.part == 0"
    gate = jobs["product"]["steps"][-1]
    assert "verify_ci_shards.py" in gate["run"] and not gate.get("continue-on-error")


def test_planner_stable_across_collection_order_and_new_files(monkeypatch):
    monkeypatch.setattr(shards, "baseline", lambda: {"a": 120, "b": 100, "c": 70})
    ids = ["new::1", "new::2", "a::3", "b::1", "c::4"]
    assert shards.partition(ids, "db") == shards.partition(reversed(ids), "db")
    assert shards.partition(ids, "db") == {"a": 0, "b": 1, "new": 2, "c": 1}
    assert shards.partition(ids, "unit")["new"] == 0


@pytest.mark.parametrize(
    "damage", ["missing", "repeated", "other-head", "inconsistent", "skip", "lost"]
)
def test_partial_or_corrupt_ci_evidence_fails_closed(tmp_path, damage):
    for i in range(3):
        folder = tmp_path / f"ci-partition-db-{i}"
        if i == 2 and damage == "lost":
            break
        folder.mkdir()
        record = {
            "collection": shards.digest(
                ["a", "b", "c", "d"] if damage == "missing" else ["a", "b", "c"]
            ),
            "executed": ["abc"[i]],
            "seconds": {str(i): 1},
            "elapsed": 1,
            "sha": "sha",
            "run_id": "42",
            "lane": "db",
            "index": i,
        }
        if i == 2:
            if damage == "repeated":
                record["executed"] = ["b"]
            if damage == "other-head":
                record["sha"] = "other"
            if damage == "inconsistent":
                record["collection"] = "other"
        (folder / "receipt.json").write_text(json.dumps(record))
        content = "<skipped/>" if damage == "skip" and i == 2 else ""
        (folder / "database-contracts.xml").write_text(f"<testcase>{content}</testcase>")
    with pytest.raises((ValueError, FileNotFoundError)):
        shards.verify(tmp_path, "db", "sha", "42")


def test_real_xdist_uses_final_marker_selection_and_proves_execution(tmp_path):
    for i in range(6):
        (tmp_path / f"test_{i}.py").write_text(
            "import pytest\n"
            "@pytest.mark.parametrize('value', [0, 1])\n"
            "def test_keep(value): pass\n"
            "@pytest.mark.skip\ndef test_exclude(): assert False\n"
        )
    for index in range(3):
        folder = tmp_path / f"ci-partition-db-{index}"
        folder.mkdir()
        env = dict(
            os.environ,
            PYTHONPATH=str(ROOT),
            PYTEST_PLUGINS="delivery_toolchain.governance.ci_shards",
            PYTEST_ADDOPTS="",
            GITHUB_SHA="sha",
            GITHUB_RUN_ID="42",
            ODP_TEST_LANE="db",
            ODP_TEST_PART=str(index),
            ODP_TEST_RECEIPT=str(folder / "receipt.json"),
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-m",
                "not skip",
                "-n2",
                "--dist=loadfile",
                "--junitxml",
                str(folder / "database-contracts.xml"),
            ],
            env=env,
            cwd=tmp_path,
            check=True,
            timeout=60,
        )
    rows, times = shards.verify(tmp_path, "db", "sha", "42")
    assert len(rows) == 3 and all("| 4 |" in row for row in rows)
    assert set(times) == {f"test_{i}.py" for i in range(6)}


def test_ci_summary_warns_without_dropping_slow_tests(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_SHA", "sha")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(shards, "baseline", lambda: {"db0.py": 50})
    for lane in ("unit", "db"):
        for i in range(3):
            folder = tmp_path / f"ci-partition-{lane}-{i}"
            folder.mkdir()
            record = {
                "collection": shards.digest(["a", "b", "c"]),
                "executed": ["abc"[i]],
                "seconds": {f"{lane}{i}.py": 100},
                "elapsed": 1600,
                "sha": "sha",
                "run_id": "42",
                "lane": lane,
                "index": i,
            }
            (folder / "receipt.json").write_text(json.dumps(record))
            (folder / "database-contracts.xml").write_text("<testcase/>")
    shards.main(tmp_path)
    assert "Regression" in summary.read_text()
    out = capsys.readouterr().out
    assert "unit partition 0" in out and "DB test file db0.py" in out


@pytest.mark.parametrize("failure", [False, True])
def test_real_xdist_counts_parent_once_and_preserves_subtest_failures(tmp_path, failure):
    (tmp_path / "test_example.py").write_text(
        "import unittest\n"
        "class Example(unittest.TestCase):\n"
        "    def test_parent(self):\n"
        "        for value in range(3):\n"
        "            with self.subTest(value=value):\n"
        f"                self.assertLess(value, {2 if failure else 3})\n"
    )
    receipt = tmp_path / "receipt.json"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-n2"],
        cwd=tmp_path,
        env=dict(
            os.environ,
            PYTHONPATH=str(ROOT),
            PYTEST_PLUGINS="delivery_toolchain.governance.ci_shards",
            PYTEST_ADDOPTS="",
            GITHUB_SHA="sha",
            GITHUB_RUN_ID="42",
            ODP_TEST_LANE="unit",
            ODP_TEST_PART="0",
            ODP_TEST_RECEIPT=str(receipt),
        ),
        timeout=60,
    )
    if failure:
        assert result.returncode == pytest.ExitCode.TESTS_FAILED
        assert not receipt.exists()
    else:
        assert result.returncode == pytest.ExitCode.OK
        data = json.loads(receipt.read_text())
        assert len(data["executed"]) == 1
        assert shards.digest(data["executed"]) == data["collection"]
