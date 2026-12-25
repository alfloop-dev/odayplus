#!/usr/bin/env python3
"""The runner lowers CPU priority for the worker, never for the supervisor."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

import common
import worker_runner

CONFIG_ENV = (
    "ORCH_CONFIG_PATH",
    "PANTHEON_CONFIG_PATH",
    "ORCH_STATUS_ROOT",
    "PANTHEON_STATUS_ROOT",
)
# The worker and a process it starts in turn both report their nice value.
REPORT_NICE = (
    "import os, subprocess, sys; print(os.getpriority(os.PRIO_PROCESS, 0), flush=True); "
    "subprocess.run([sys.executable, '-c', 'import os; print(os.getpriority(os.PRIO_PROCESS, 0))'], check=True)"
)


def own_nice() -> int:
    return os.getpriority(os.PRIO_PROCESS, 0)


class RunnerCpuPriorityTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.status_path = self.root / "status.json"
        # These tests may themselves run inside a worker that is already niced.
        self.base = own_nice()

    def _config(self, worker_runtime: dict[str, object]) -> Path:
        example = json.loads((THIS_DIR / "config.example.json").read_text(encoding="utf-8"))
        example["worker_runtime"] = {**example["worker_runtime"], **worker_runtime}
        path = self.root / "config.json"
        path.write_text(json.dumps(example), encoding="utf-8")
        return path

    def _launch(self, config_path: Path) -> tuple[list[int], dict[str, object], str]:
        """Launch through the supervisor's own entry point and return what the worker saw."""
        env = {key: value for key, value in os.environ.items() if key not in CONFIG_ENV}
        env["ORCH_CONFIG_PATH"] = str(config_path)
        log_path = self.root / "worker.log"
        process, _ = common.spawn_background_process(
            [sys.executable, "-c", REPORT_NICE],
            cwd=self.root,
            log_path=log_path,
            env=env,
            run_id="nice-run",
            heartbeat_path=self.root / "heartbeat.json",
            status_path=self.status_path,
        )
        self.assertEqual(process.wait(timeout=60), 0, log_path.read_text(encoding="utf-8"))
        log = log_path.read_text(encoding="utf-8")
        reported = [int(line) for line in log.splitlines() if line.strip().isdigit()]
        return reported, json.loads(self.status_path.read_text(encoding="utf-8")), log

    def test_worker_tree_gets_configured_nice_and_launcher_keeps_its_own(self) -> None:
        wanted = min(19, self.base + 5)
        reported, status, _ = self._launch(self._config({"runner_nice": wanted}))
        self.assertEqual(reported, [wanted, wanted])
        self.assertEqual(own_nice(), self.base)
        self.assertEqual(
            status["cpu_priority"], {"requested_nice": wanted, "nice": wanted, "message": None}
        )

    def test_default_is_ten(self) -> None:
        self.assertEqual(worker_runner.DEFAULT_RUNNER_NICE, 10)
        reported, _, log = self._launch(self._config({}))
        self.assertEqual(reported, [max(10, self.base)] * 2)
        self.assertNotIn("worker_runner:", log)

    def test_zero_leaves_priority_alone(self) -> None:
        config_path = self._config({"runner_nice": 0})
        reported, status, log = self._launch(config_path)
        self.assertEqual(reported, [self.base] * 2)
        self.assertIsNone(status["cpu_priority"]["message"])
        self.assertNotIn("worker_runner:", log)
        with (
            mock.patch.dict(os.environ, {"ORCH_CONFIG_PATH": str(config_path)}),
            mock.patch.object(worker_runner.os, "setpriority") as setpriority,
        ):
            worker_runner.lower_cpu_priority()
        setpriority.assert_not_called()

    def test_unreadable_config_still_starts_worker_with_default(self) -> None:
        reported, status, log = self._launch(self.root / "missing.json")
        self.assertEqual(reported, [max(10, self.base)] * 2)
        self.assertIn("config unavailable", status["cpu_priority"]["message"])
        self.assertIn("cpu_priority in the runner status file", log)

    def test_refused_priority_still_starts_worker_and_records_why(self) -> None:
        config_path = self._config({"runner_nice": 19})
        output = self.root / "child.txt"
        child = f"import os; open({str(output)!r}, 'w').write(str(os.getpriority(os.PRIO_PROCESS, 0)))"
        with (
            mock.patch.dict(os.environ, {"ORCH_CONFIG_PATH": str(config_path)}),
            mock.patch.object(worker_runner.os, "getpriority", return_value=0),
            mock.patch.object(worker_runner.os, "setpriority", side_effect=PermissionError(13, "refused")),
            mock.patch.object(worker_runner.signal, "signal"),
        ):
            exit_code = worker_runner.main([
                "--run-id", "refused-run",
                "--heartbeat-path", str(self.root / "heartbeat.json"),
                "--status-path", str(self.status_path),
                "--", sys.executable, "-c", child,
            ])
        self.assertEqual(exit_code, 0)
        self.assertEqual(int(output.read_text(encoding="utf-8")), self.base)
        status = json.loads(self.status_path.read_text(encoding="utf-8"))
        self.assertEqual(status["status"], "completed")
        self.assertIn("nice 19 not applied: PermissionError", status["cpu_priority"]["message"])

    def test_config_rejects_values_outside_the_nice_range(self) -> None:
        for value in (-1, 20, "10"):
            with self.subTest(value=value), self.assertRaises(common.ConfigError):
                common.load_config(self._config({"runner_nice": value}))


if __name__ == "__main__":
    unittest.main()
