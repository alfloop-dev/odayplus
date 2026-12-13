"""Opt-in pytest plugin. Each xdist worker partitions the final marker selection."""

import collections
import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from .verify_ci_shards import digest, partition


def pytest_configure(config):
    if hasattr(config, "workerinput"):
        # Nested pytest invocations inside product tests must not inherit this plugin.
        os.environ.pop("PYTEST_PLUGINS", None)
    else:
        config.pluginmanager.register(Receipt())


def fingerprint(nodeid):
    return hashlib.sha256(nodeid.encode()).hexdigest()


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_collection_modifyitems(config, items):
    result = yield
    if not hasattr(config, "workerinput"):
        return result
    ids = [item.nodeid for item in items]
    plan = partition(ids, os.environ["ODP_TEST_LANE"])
    index = int(os.environ["ODP_TEST_PART"])
    keep, omit = [], []
    for item in items:
        group = plan[item.nodeid.split("::", 1)[0]]
        (keep if group == index else omit).append(item)
    config.hook.pytest_deselected(items=omit)
    items[:] = keep
    config.workeroutput["partition"] = (
        digest(map(fingerprint, ids)),
        digest(fingerprint(item.nodeid) for item in keep),
    )
    return result


class Receipt:
    """The controller counts actual reports, including unit fixture skips, exactly once."""

    def __init__(self):
        self.started = time.monotonic()
        self.collections = set()
        self.executed = []
        self.seconds = collections.Counter()

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        self.collections.add(tuple(node.workeroutput.get("partition", ())))

    def pytest_runtest_logreport(self, report):
        # Subtests share the parent nodeid and their time is already part of its call.
        # pytest still propagates their failures through the session exit status.
        if isinstance(report, getattr(pytest, "SubtestReport", ())):
            return
        self.seconds[report.nodeid.split("::", 1)[0]] += report.duration
        if report.when == "call" or (report.when == "setup" and report.skipped):
            self.executed.append(fingerprint(report.nodeid))

    def pytest_sessionfinish(self, session, exitstatus):
        if exitstatus:
            return
        if len(self.collections) != 1 or () in self.collections:
            raise pytest.UsageError("Missing or inconsistent xdist collection")
        full, selected = self.collections.pop()
        if not self.executed or digest(self.executed) != selected:
            raise pytest.UsageError("Execution does not match selected tests")
        receipt = {
            "sha": os.environ["GITHUB_SHA"],
            "run_id": os.environ["GITHUB_RUN_ID"],
            "lane": os.environ["ODP_TEST_LANE"],
            "index": int(os.environ["ODP_TEST_PART"]),
            "collection": full,
            "executed": sorted(self.executed),
            "seconds": {k: round(v, 3) for k, v in self.seconds.items()},
            "elapsed": round(time.monotonic() - self.started, 2),
        }
        Path(os.environ["ODP_TEST_RECEIPT"]).write_text(json.dumps(receipt))
