"""Plan CI partitions and verify their union with only the standard library."""

import hashlib
import json
import os
import statistics
import sys
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree

PARTS = 3


def baseline():
    path = Path(__file__).with_name("ci_db_timings.json")
    return json.loads(path.read_text())["median_seconds"]


def partition(nodeids, lane):
    """Schedule whole files longest first. New files always participate."""
    counts = Counter(node.split("::", 1)[0] for node in nodeids)
    timings = baseline() if lane == "db" else {}
    typical = statistics.median(timings.values()) if timings else 1
    weights = {path: timings.get(path, max(typical, count)) for path, count in counts.items()}
    loads = [0.0] * PARTS
    assignments = {}
    for path in sorted(weights, key=lambda key: (-weights[key], key)):
        index = min(range(PARTS), key=loads.__getitem__)
        assignments[path] = index
        loads[index] += weights[path]
    return assignments


def digest(values):
    return hashlib.sha256(json.dumps(sorted(values)).encode()).hexdigest()


def verify(directory, lane, sha, run_id):
    executed = []
    expected = set()
    rows = []
    times = {}
    for index in range(PARTS):
        folder = directory / f"ci-partition-{lane}-{index}"
        data = json.loads((folder / "receipt.json").read_text())
        if (data["sha"], data["run_id"], data["lane"], data["index"]) != (sha, run_id, lane, index):
            raise ValueError(f"Wrong check or revision in {folder}")
        ids = data["executed"]
        if not ids or times.keys() & data["seconds"].keys():
            raise ValueError(f"Empty partition or file assigned twice in {folder}")
        if lane == "db":
            report = ElementTree.parse(folder / "database-contracts.xml")
            if len(list(report.iter("testcase"))) != len(ids) or any(
                next(report.iter(key), None) is not None for key in ("skipped", "failure", "error")
            ):
                raise ValueError(f"Missing, skipped or failed SQL controls in {folder}")
        executed.extend(ids)
        expected.add(data["collection"])
        times.update(data["seconds"])
        minutes = data["elapsed"] / 60
        rows.append(f"| {lane} | {index} | {len(ids)} | {minutes:.1f} |")
        if minutes > 25:
            print(f"::warning::{lane} partition {index} took {minutes:.1f} minutes (target 25)")
    if len(executed) != len(set(executed)) or expected != {digest(executed)}:
        raise ValueError(f"{lane}: incomplete, repeated or inconsistent test collection")
    return rows, times


def main(directory):
    rows = ["## Product tests"]
    history = baseline()
    for lane in ("db", "unit"):
        table, times = verify(
            directory, lane, os.environ["GITHUB_SHA"], os.environ["GITHUB_RUN_ID"]
        )
        rows.extend(["", "| Suite | Partition | Tests | Minutes |", "|---|---|---:|---:|", *table])
        slowest = sorted(times, key=times.get, reverse=True)[:5]
        rows.append(f"\n**{lane} slowest files** (cumulative worker time)\n")
        rows.extend(f"- `{path}` {times[path]:.1f}s" for path in slowest)
        if lane == "db":
            for path, value in sorted(times.items()):
                ref = history.get(path)
                if ref is not None and value > max(1.5 * ref, ref + 30):
                    rows.append(f"- **Regression** `{path}` {ref:.1f}s → {value:.1f}s")
                    print(f"::warning::DB test file {path} took {value:.1f}s vs {ref:.1f}s median")
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as summary:
        print("\n".join(rows), file=summary)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
