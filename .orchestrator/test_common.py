#!/usr/bin/env python3
from __future__ import annotations

import copy
import gzip
import json
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import common


class PlanningSharedFilesTests(unittest.TestCase):
    def test_planning_shared_files_follow_active_session_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            planning_dir = root / "docs" / "02-architecture" / "consensus" / "sessions" / "phase3-test"
            planning_dir.mkdir(parents=True)
            readme = planning_dir / "README.md"
            session_file = planning_dir / "planning-session.json"
            state_file = root / ".orchestrator" / "planning-state.json"
            state_file.parent.mkdir(parents=True)
            readme.write_text("# phase3\n", encoding="utf-8")
            session_file.write_text("{}", encoding="utf-8")
            state_file.write_text(
                json.dumps(
                    {
                        "status": "active",
                        "session_file": str(session_file),
                        "artifacts": {
                            "planning_readme": {
                                "path": str(readme),
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            with mock.patch.object(common, "PLANNING_STATE_PATH", state_file):
                files = common.planning_shared_files()

        self.assertEqual(files, [readme, session_file])


class JsonLoadResilienceTests(unittest.TestCase):
    def test_load_json_retries_after_transient_decode_error(self) -> None:
        payload = {"ok": True}
        with (
            mock.patch.object(Path, "exists", return_value=True),
            mock.patch.object(Path, "read_text", side_effect=['{"broken": 1}{"extra": 2}', json.dumps(payload)]),
            mock.patch.object(common.time, "sleep") as sleep,
        ):
            result = common.load_json(Path("/tmp/transient.json"), default={})

        self.assertEqual(result, payload)
        sleep.assert_called_once()

    def test_comment_stripper_preserves_urls_and_still_strips_comments(self) -> None:
        document = json.dumps({"pr_url": "https://github.com/alfloop-dev/odayplus/pull/505"}, indent=2)
        self.assertEqual(common.strip_json_comments(document), document)

        commented = '{\n  // lead\n  "a": 1, /* block */ "b": "x//y"\n}'
        self.assertEqual(json.loads(common.strip_json_comments(commented)), {"a": 1, "b": "x//y"})

    def test_load_json_reports_the_error_from_the_file_as_written(self) -> None:
        # A state file with two stray trailing bytes must report the trailing
        # garbage, not a phantom defect the sanitizer introduced elsewhere.
        corrupt = json.dumps({"pr_url": "https://github.com/alfloop-dev/odayplus/pull/505"}, indent=2) + "\\n"
        with (
            mock.patch.object(Path, "exists", return_value=True),
            mock.patch.object(Path, "read_text", return_value=corrupt),
            mock.patch.object(common.time, "sleep"),
            self.assertRaises(json.JSONDecodeError) as raised,
        ):
            common.load_json(Path("/tmp/corrupt.json"), default={})

        self.assertIn("Extra data", str(raised.exception))
        self.assertNotIn("control character", str(raised.exception))

    def test_load_jsonl_retries_after_transient_decode_error(self) -> None:
        with (
            mock.patch.object(Path, "exists", return_value=True),
            mock.patch.object(
                Path,
                "read_text",
                side_effect=['{"id": 1}{"id": 2}\n', '{"id": 1}\n{"id": 2}\n'],
            ),
            mock.patch.object(common.time, "sleep") as sleep,
        ):
            rows = common.load_jsonl(Path("/tmp/transient.jsonl"))

        self.assertEqual(rows, [{"id": 1}, {"id": 2}])
        sleep.assert_called_once()


class ConfigContractTests(unittest.TestCase):
    def _write(self, root: Path, name: str, payload: dict) -> Path:
        path = root / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_missing_runtime_config_never_falls_back_to_example(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = Path(tmpdir) / "config.json"
            with self.assertRaisesRegex(common.ConfigError, "does not exist"):
                common.load_config(missing)

    def test_unknown_fixed_key_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._write(
                Path(tmpdir),
                "runtime.json",
                {"supervisor": {"poll_interval_seconds": 30, "typo_seconds": 1}},
            )
            with self.assertRaisesRegex(common.ConfigError, "typo_seconds"):
                common.load_config(path)

    def test_retired_worker_tree_guard_is_dropped_before_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = self._write(
                Path(tmpdir),
                "runtime.json",
                {
                    "worker_tree_guard": {"enabled": True, "mode": "block"},
                    "supervisor": {"poll_interval_seconds": 30},
                },
            )

            loaded = common.load_config(path)

        self.assertNotIn("worker_tree_guard", loaded)
        self.assertEqual(loaded["supervisor"]["poll_interval_seconds"], 30)

    def test_retired_review_churn_settings_are_removed_from_base_and_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            legacy = {"worker_reassignment": {"enabled": True, "review_churn": {
                "enabled": True, "eligible_statuses": ["todo", "in_progress"],
                "reassign_after_reopens": 2, "require_different_account_pool": True,
            }}}
            base = self._write(root, "config.json", legacy)
            overlay = self._write(root, "config.local.json", {"worker_reassignment": {"review_churn": {
                "reassign_after_reopens": 99, "require_different_account_pool": False,
                "enabled": False,
            }}})
            before = (base.read_bytes(), overlay.read_bytes())
            loaded = common.load_config(base, overlay_paths=(overlay,))
            self.assertEqual(loaded["worker_reassignment"], {"enabled": True, "review_churn": {
                "enabled": False, "eligible_statuses": ["todo", "in_progress"],
            }})
            self.assertEqual((base.read_bytes(), overlay.read_bytes()), before)
            self.assertIn("reassign_after_reopens", legacy["worker_reassignment"]["review_churn"])
            # Only the explicitly retired keys are ignored, never malformed
            # sections, unrelated unknown settings or direct schema validation.
            with self.assertRaises(common.ConfigError):
                common.validate_config(legacy, source=base)
            for churn in ({"typo": True}, "invalid", ["enabled"]):
                bad = self._write(root, "bad.json", {"worker_reassignment": {"review_churn": churn}})
                with self.assertRaises(common.ConfigError):
                    common.load_config(bad)

    def test_retired_churn_human_escalation_is_dropped_from_each_config_layer(self) -> None:
        for base_value in (None, 0, 9):
            for overlay_value in (None, 0, 17):
                with self.subTest(base=base_value, overlay=overlay_value), tempfile.TemporaryDirectory() as tmpdir:
                    root = Path(tmpdir)
                    base_churn = {"enabled": True, "eligible_statuses": ["in_progress"]}
                    overlay_churn = {"enabled": False}
                    for churn, value in ((base_churn, base_value), (overlay_churn, overlay_value)):
                        if value is not None:
                            churn["escalate_to_human_after_reopens"] = value
                    payload = {"worker_reassignment": {"review_churn": base_churn}}
                    override = {"worker_reassignment": {"review_churn": overlay_churn}}
                    original = copy.deepcopy((payload, override))
                    base = self._write(root, "config.json", payload)
                    overlay = self._write(root, "config.local.json", override)
                    before = (base.read_bytes(), overlay.read_bytes())
                    loaded = common.load_config(base, overlay_paths=(overlay,))
                    self.assertEqual(loaded["worker_reassignment"]["review_churn"],
                                     {"enabled": False, "eligible_statuses": ["in_progress"]})
                    self.assertEqual((base.read_bytes(), overlay.read_bytes()), before)
                    self.assertEqual((payload, override), original)
                    for document in (payload, override):
                        if "escalate_to_human_after_reopens" in document["worker_reassignment"]["review_churn"]:
                            with self.assertRaisesRegex(common.ConfigError, "escalate_to_human_after_reopens"):
                                common.validate_config(document, source=base)
                    overlay_churn["unknown_churn_rule"] = True
                    self._write(root, "config.local.json", override)
                    with self.assertRaisesRegex(common.ConfigError, "unknown_churn_rule"):
                        common.load_config(base, overlay_paths=(overlay,))

    def test_json_comments_are_rejected_in_runtime_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "runtime.json"
            path.write_text('{\n  // not runtime JSON\n  "supervisor": {}\n}\n', encoding="utf-8")
            with self.assertRaisesRegex(common.ConfigError, "Unable to parse"):
                common.load_config(path)

    def test_dynamic_agent_name_still_validates_agent_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            valid = self._write(
                root,
                "valid.json",
                {"agents": {"codex_future": {"display_name": "CodexFuture", "provider": "codex"}}},
            )
            invalid = self._write(
                root,
                "invalid.json",
                {"agents": {"codex_future": {"display_name": "CodexFuture", "typo": True}}},
            )

            self.assertEqual(common.load_config(valid)["agents"]["codex_future"]["provider"], "codex")
            with self.assertRaisesRegex(common.ConfigError, "typo"):
                common.load_config(invalid)

    HISTORICAL_LABELS = ["Codex foreground", "Codex-foreground"]

    def test_source_aliases_are_an_optional_agent_field_of_the_normal_loader(self) -> None:
        codex = {"display_name": "Codex", "provider": "codex", "account_pool": "codex_bjoe"}
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            declared = self._write(
                root,
                "declared.json",
                {"agents": {"codex": {**codex, "source_aliases": self.HISTORICAL_LABELS}}},
            )
            empty = self._write(root, "empty.json", {"agents": {"codex": {**codex, "source_aliases": []}}})
            absent = self._write(root, "absent.json", {"agents": {"codex": codex}})
            overlay = self._write(
                root,
                "overlay.json",
                {"agents": {"codex": {"source_aliases": self.HISTORICAL_LABELS}}},
            )

            self.assertEqual(
                common.load_config(declared)["agents"]["codex"]["source_aliases"], self.HISTORICAL_LABELS
            )
            self.assertEqual(common.load_config(empty)["agents"]["codex"]["source_aliases"], [])
            self.assertNotIn("source_aliases", common.load_config(absent)["agents"]["codex"])
            # The overlay adds only the aliases; the base record is kept as it is.
            merged = common.load_config(absent, overlay_paths=(overlay,))
            self.assertEqual(merged["agents"]["codex"], {**codex, "source_aliases": self.HISTORICAL_LABELS})

    def test_malformed_source_aliases_are_refused_by_the_normal_loader(self) -> None:
        malformed = (
            "Codex foreground",
            None,
            {"Codex foreground": True},
            [None],
            [1],
            [["Codex foreground"]],
            [""],
            ["   "],
            [" Codex foreground"],
            ["Codex foreground "],
            ["Codex foreground\n"],
            ["Codex\nforeground"],
            ["Codex foreground", ""],
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            for value in malformed:
                with self.subTest(value=value):
                    path = self._write(root, "runtime.json", {"agents": {"codex": {"source_aliases": value}}})
                    with self.assertRaisesRegex(common.ConfigError, "agents.codex.source_aliases"):
                        common.load_config(path)
            # An overlay is validated by the same one loader.
            base = self._write(root, "base.json", {"agents": {"codex": {"display_name": "Codex"}}})
            overlay = self._write(root, "overlay.json", {"agents": {"codex": {"source_aliases": [""]}}})
            with self.assertRaisesRegex(common.ConfigError, "agents.codex.source_aliases"):
                common.load_config(base, overlay_paths=(overlay,))

    def test_source_aliases_do_not_open_any_other_field_or_object(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            for name, payload, refused in (
                ("near", {"agents": {"codex": {"source_alias": ["Codex foreground"]}}}, "source_alias"),
                (
                    "sibling",
                    {"agents": {"codex": {"source_aliases": ["Codex foreground"], "typo": True}}},
                    "typo",
                ),
                (
                    "pool",
                    {"account_pools": {"codex_bjoe": {"source_aliases": ["Codex foreground"]}}},
                    "source_aliases",
                ),
                ("root", {"source_aliases": {"Codex foreground": "codex"}}, "source_aliases"),
            ):
                with self.subTest(case=name):
                    path = self._write(root, f"{name}.json", payload)
                    with self.assertRaisesRegex(common.ConfigError, refused):
                        common.load_config(path)

    def test_explicit_overlay_is_deep_merged_by_the_canonical_loader(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            base = self._write(
                root,
                "runtime.json",
                {"supervisor": {"poll_interval_seconds": 30, "stall_after_seconds": 600}},
            )
            overlay = self._write(
                root,
                "runtime.local.json",
                {"supervisor": {"poll_interval_seconds": 60}},
            )

            merged = common.load_config(base, overlay_paths=(overlay,))

        self.assertEqual(merged["supervisor"]["poll_interval_seconds"], 60)
        self.assertEqual(merged["supervisor"]["stall_after_seconds"], 600)

    def test_runtime_config_environment_selects_the_same_config_for_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime = self._write(
                Path(tmpdir),
                "supervisor-runtime.json",
                {"supervisor": {"poll_interval_seconds": 45}},
            )
            with mock.patch.dict(
                common.os.environ,
                {common.CONFIG_PATH_ENV_VAR: str(runtime)},
                clear=False,
            ):
                loaded = common.load_config()
                worker_env = common.delivery_runtime_env(
                    {"paths": {"status_file": str(Path(tmpdir) / "ai-status.json")}}
                )

        self.assertEqual(loaded["supervisor"]["poll_interval_seconds"], 45)
        self.assertEqual(worker_env[common.CONFIG_PATH_ENV_VAR], str(runtime))

    def test_load_config_resolves_from_authoritative_status_root_when_env_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            status_root = Path(tmpdir)
            orch_dir = status_root / ".orchestrator"
            orch_dir.mkdir(parents=True)
            config_file = orch_dir / "config.json"
            config_file.write_text(
                json.dumps({
                    "supervisor": {"poll_interval_seconds": 25},
                    "paths": {"status_file": "ai-status.json"},
                }),
                encoding="utf-8",
            )
            with mock.patch.dict(
                common.os.environ,
                {
                    common.STATUS_ROOT_ENV_VAR: str(status_root),
                    common.CONFIG_PATH_ENV_VAR: "",
                    common.LEGACY_CONFIG_PATH_ENV_VAR: "",
                },
                clear=False,
            ):
                loaded = common.load_config()

            self.assertEqual(loaded["supervisor"]["poll_interval_seconds"], 25)
            # Relative paths in config are anchored to status_root
            self.assertEqual(loaded["paths"]["status_file"], str(status_root / "ai-status.json"))


class FailureSummaryTests(unittest.TestCase):
    def test_summarize_failure_reason_treats_claude_credit_balance_as_quota(self) -> None:
        result = common.summarize_failure_reason("Credit balance is too low", "Claude")

        self.assertEqual(result["kind"], "quota")
        self.assertEqual(result["summary"], "Credit balance is too low")

    def test_summarize_failure_reason_treats_github_cli_auth_as_tool_auth(self) -> None:
        result = common.summarize_failure_reason("GitHub CLI is not authenticated. Run gh auth login.", "Claude2")

        self.assertEqual(result["kind"], "tool_auth")
        self.assertEqual(result["summary"], "GitHub CLI auth unavailable")

    def test_summarize_failure_reason_treats_codex_usage_limit_as_quota(self) -> None:
        result = common.summarize_failure_reason(
            "ERROR: You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to purchase more credits or try again at 7:00 PM.",
            "Codex",
        )

        self.assertEqual(result["kind"], "quota")
        self.assertEqual(result["summary"], "Codex usage limit reached")

    def test_summarize_failure_reason_treats_codex_config_parse_as_provider_config(self) -> None:
        result = common.summarize_failure_reason(
            "Error loading config.toml: unknown variant `priority`, expected `fast` or `flex` in `service_tier`",
            "Codex",
        )

        self.assertEqual(result["kind"], "provider_config")
        self.assertEqual(result["summary"], "Provider config invalid")


class GithubCliEnvTests(unittest.TestCase):
    def test_preserve_github_cli_auth_env_keeps_source_config_when_home_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            gh_config = root / ".config" / "gh"
            gh_config.mkdir(parents=True)
            env = {"HOME": str(root / ".claude2")}

            common.preserve_github_cli_auth_env(env, {"HOME": str(root)})

        self.assertEqual(env["GH_CONFIG_DIR"], str(gh_config))

    def test_preserve_github_cli_auth_env_respects_explicit_config_dir(self) -> None:
        env = {"GH_CONFIG_DIR": "~/custom-gh"}

        common.preserve_github_cli_auth_env(env, {"HOME": "/tmp/ignored"})

        self.assertEqual(env["GH_CONFIG_DIR"], str(Path("~/custom-gh").expanduser()))


class ClaudeAuthTests(unittest.TestCase):
    """`claude_auth_ready` is one offline, read-only rule for probe and delivery."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config_dir = Path(tmp.name) / "claude-slot"
        self.config_dir.mkdir()
        self.now_ms = int(common.time.time() * 1000)
        # Any token-endpoint call would be a paid/online side effect.
        urlopen = mock.patch("urllib.request.urlopen", side_effect=AssertionError("network used"))
        urlopen.start()
        self.addCleanup(urlopen.stop)

    def _write_credentials(self, **oauth: object) -> bytes:
        path = self.config_dir / ".credentials.json"
        path.write_text(json.dumps({"claudeAiOauth": oauth}), encoding="utf-8")
        return path.read_bytes()

    def _env(self, **extra: str) -> dict[str, str]:
        return {"CLAUDE_CONFIG_DIR": str(self.config_dir), **extra}

    def _supervisor_home(self) -> str:
        """A home of the supervisor's own, empty, so no test reads a real login."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def _status(self, payload: object = None, returncode: int = 0) -> mock.Mock:
        stdout = json.dumps({"loggedIn": True} if payload is None else payload)
        return mock.Mock(returncode=returncode, stdout=stdout)

    def test_manual_token_refresh_branch_is_gone(self) -> None:
        self.assertFalse(hasattr(common, "refresh_claude_oauth_tokens"))
        self.assertFalse(hasattr(common, "CLAUDE_OAUTH_TOKEN_URL"))

    def test_long_lived_env_token_without_stored_login_is_ready(self) -> None:
        # Short, non-sensitive fakes retain the prefix required by the env parser.
        env = self._env(CLAUDE_CODE_OAUTH_TOKEN="sk-ant-fake")
        with mock.patch.object(common, "run_command") as run_command:
            self.assertTrue(common.claude_auth_ready("claude", env=env))
        run_command.assert_not_called()
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-fake")

    def test_idle_slot_with_lapsed_access_token_is_ready_without_refreshing(self) -> None:
        before = self._write_credentials(
            accessToken="sk-ant-oat01-old",
            refreshToken="old-refresh",
            expiresAt=self.now_ms - 3_600_000,
            refreshTokenExpiresAt=self.now_ms + 86_400_000,
        )
        env = self._env()
        with mock.patch.object(common, "run_command", return_value=self._status()) as run_command:
            self.assertTrue(common.claude_auth_ready("claude", env=env))
        run_command.assert_called_once_with(
            ["claude", "auth", "status"], env=env, timeout=common.CLAUDE_AUTH_STATUS_TIMEOUT_SECONDS
        )
        self.assertEqual((self.config_dir / ".credentials.json").read_bytes(), before)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)

    def test_fresh_stored_login_is_ready(self) -> None:
        self._write_credentials(accessToken="sk-ant-oat01-new", expiresAt=self.now_ms + 3_600_000)
        with mock.patch.object(common, "run_command", return_value=self._status()):
            self.assertTrue(common.claude_auth_ready("claude", env=self._env()))

    def test_lapsed_login_without_usable_refresh_token_is_not_ready(self) -> None:
        for refresh_fields in (
            {},
            {"refreshToken": ""},
            {"refreshToken": "old-refresh", "refreshTokenExpiresAt": self.now_ms - 60_000},
            {"refreshToken": "old-refresh", "refreshTokenExpiresAt": "not-a-timestamp"},
        ):
            with self.subTest(refresh_fields=refresh_fields):
                before = self._write_credentials(
                    accessToken="sk-ant-oat01-old", expiresAt=self.now_ms - 60_000, **refresh_fields
                )
                with mock.patch.object(common, "run_command", return_value=self._status()):
                    self.assertFalse(common.claude_auth_ready("claude", env=self._env()))
                self.assertEqual((self.config_dir / ".credentials.json").read_bytes(), before)

    def test_logged_out_or_unreadable_status_is_not_ready(self) -> None:
        self._write_credentials(accessToken="sk-ant-oat01-new", expiresAt=self.now_ms + 3_600_000)
        for status in (
            self._status({"loggedIn": False}),
            self._status([1]),
            self._status(returncode=1),
            mock.Mock(returncode=0, stdout=""),
            mock.Mock(returncode=0, stdout="not json"),
        ):
            with self.subTest(status=status), mock.patch.object(common, "run_command", return_value=status):
                self.assertFalse(common.claude_auth_ready("claude", env=self._env()))

    def test_hung_or_vanished_cli_status_is_not_ready(self) -> None:
        self._write_credentials(accessToken="sk-ant-oat01-new", expiresAt=self.now_ms + 3_600_000)
        for error in (
            subprocess.TimeoutExpired(["claude", "auth", "status"], common.CLAUDE_AUTH_STATUS_TIMEOUT_SECONDS),
            FileNotFoundError("claude"),
        ):
            with self.subTest(error=type(error).__name__), mock.patch.object(common, "run_command", side_effect=error):
                env = common.ClaudeRuntimeEnv(self._env())
                self.assertFalse(common.claude_auth_ready("claude", env=env))
                # No answer about the login, which is not the same as logged out.
                self.assertTrue(env.login_status_unanswered)
                self.assertFalse(common.claude_auth_ready("claude", env=self._env()))
        # The next check that answers clears it, whatever the answer.
        for status, ready in ((self._status({"loggedIn": False}), False), (self._status(), True)):
            with self.subTest(answered=ready), mock.patch.object(common, "run_command", return_value=status):
                self.assertEqual(common.claude_auth_ready("claude", env=env), ready)
                self.assertFalse(env.login_status_unanswered)

    def test_logged_in_status_without_stored_credentials_is_not_ready(self) -> None:
        with mock.patch.object(common, "run_command", return_value=self._status()):
            self.assertFalse(common.claude_auth_ready("claude", env=self._env()))
        self.assertFalse((self.config_dir / ".credentials.json").exists())

    def test_missing_binary_is_not_ready(self) -> None:
        with mock.patch.object(common, "run_command") as run_command:
            self.assertFalse(common.claude_auth_ready(None, env=self._env()))
        run_command.assert_not_called()

    def test_env_token_mirroring_lapsed_login_is_dropped_so_cli_renews_it(self) -> None:
        self._write_credentials(
            accessToken="sk-ant-fake-old",
            refreshToken="old-refresh",
            expiresAt=self.now_ms - 60_000,
            refreshTokenExpiresAt=self.now_ms + 86_400_000,
        )
        # Even one the slot configures itself: a copy of the stored access token
        # is not a login of its own.
        for runtime in ({}, {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-fake-old"}}):
            with self.subTest(runtime=runtime):
                env = common.apply_claude_oauth_token_file(
                    self._env(CLAUDE_CODE_OAUTH_TOKEN="sk-ant-fake-old"), runtime
                )
                self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)
                with mock.patch.object(common, "run_command", return_value=self._status()):
                    self.assertTrue(common.claude_auth_ready("claude", env=env))

    def test_env_token_mirroring_unrenewable_login_is_not_ready(self) -> None:
        self._write_credentials(accessToken="sk-ant-oat01-old", expiresAt=self.now_ms - 60_000)
        runtime = {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-old"}}
        env = common.apply_claude_oauth_token_file(self._env(**runtime["env"]), runtime)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)
        with mock.patch.object(common, "run_command", return_value=self._status()):
            self.assertFalse(common.claude_auth_ready("claude", env=env))

    def test_fresh_stored_login_wins_over_stale_env_token_without_copying_it(self) -> None:
        self._write_credentials(
            accessToken="sk-ant-oat01-new", refreshToken="new-refresh", expiresAt=self.now_ms + 3_600_000
        )
        parent = self._env(CLAUDE_CODE_OAUTH_TOKEN="sk-ant-fake-env")
        with mock.patch.dict(os.environ, parent, clear=True):
            env = common.apply_claude_oauth_token_file(dict(parent), {})
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)
        with mock.patch.object(common, "run_command", return_value=self._status()):
            self.assertTrue(common.claude_auth_ready("claude", env=env))
        self.assertNotIn("sk-ant-oat01-new", env.values())
        self.assertNotIn("new-refresh", env.values())

    def test_distinct_long_lived_env_token_stays_when_stored_login_lapsed(self) -> None:
        self._write_credentials(
            accessToken="sk-ant-oat01-expired", refreshToken="old-refresh", expiresAt=self.now_ms - 60_000
        )
        env = self._env(CLAUDE_CODE_OAUTH_TOKEN="sk-ant-fake")
        self.assertTrue(common.claude_auth_ready("claude", env=env))
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-fake")

    def test_malformed_credentials_are_no_login_instead_of_an_error(self) -> None:
        path = self.config_dir / ".credentials.json"
        overflow = b'{"claudeAiOauth": {"accessToken": "sk-ant-oat01-old", "expiresAt": 1e999}}'
        for content in (b"[1]", b'"text"', b"not json", b"\xff\xfe", b'{"claudeAiOauth": [1]}', overflow):
            with self.subTest(content=content), mock.patch.object(common.time, "sleep"):
                path.write_bytes(content)
                with mock.patch.object(common, "run_command", return_value=self._status()):
                    self.assertFalse(common.claude_auth_ready("claude", env=self._env()))
                # A configured long-lived token does not depend on that file.
                runtime = {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-explicit"}}
                env = common.apply_claude_oauth_token_file(self._env(**runtime["env"]), runtime)
                self.assertTrue(common.claude_auth_ready("claude", env=env))
                self.assertEqual(path.read_bytes(), content)
        path.unlink()
        path.mkdir()
        with mock.patch.object(common, "run_command", return_value=self._status()):
            self.assertFalse(common.claude_auth_ready("claude", env=self._env()))

    def test_env_none_reads_process_env_without_mutating_it(self) -> None:
        self._write_credentials(
            accessToken="sk-ant-oat01-old",
            refreshToken="old-refresh",
            expiresAt=self.now_ms - 60_000,
        )
        with mock.patch.dict(
            os.environ,
            {"CLAUDE_CONFIG_DIR": str(self.config_dir), "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-old"},
            clear=False,
        ):
            self.assertTrue(common.claude_auth_ready("claude"))
            self.assertEqual(os.environ["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-oat01-old")

    def test_token_inherited_from_another_profile_is_not_this_slots_login(self) -> None:
        parent = {"HOME": self._supervisor_home(), "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-parent"}
        with mock.patch.dict(os.environ, parent, clear=True):
            env = {**parent, "CLAUDE_CONFIG_DIR": str(self.config_dir)}
            common.apply_claude_oauth_token_file(env, {"env": {"CLAUDE_CONFIG_DIR": str(self.config_dir)}})
            self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)

            # Same profile as the supervisor: the token is this slot's own env.
            same = dict(parent)
            common.apply_claude_oauth_token_file(same, {})
            self.assertEqual(same["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-oat01-parent")
            self.assertEqual(os.environ["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-oat01-parent")

    def test_inherited_token_on_same_profile_yields_only_to_a_usable_stored_login(self) -> None:
        lapsed = self.now_ms - 60_000
        cases = (
            ("fresh", {"expiresAt": self.now_ms + 3_600_000}, False),
            ("renewable", {"expiresAt": lapsed, "refreshToken": "old-refresh"}, False),
            ("unrenewable", {"expiresAt": lapsed}, True),
            ("refresh_expired", {"expiresAt": lapsed, "refreshToken": "old-refresh",
                                 "refreshTokenExpiresAt": lapsed}, True),
        )
        parent = self._env(CLAUDE_CODE_OAUTH_TOKEN="sk-ant-fake-env")
        with mock.patch.dict(os.environ, parent, clear=True):
            for name, oauth, kept in cases:
                with self.subTest(stored_login=name):
                    before = self._write_credentials(accessToken="sk-ant-oat01-renewed", **oauth)
                    env = common.apply_claude_oauth_token_file(dict(parent), {})
                    self.assertEqual("CLAUDE_CODE_OAUTH_TOKEN" in env, kept)
                    self.assertEqual((self.config_dir / ".credentials.json").read_bytes(), before)

                    # A token this slot configures itself is not an inherited one.
                    runtime = {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-explicit"}}
                    explicit = common.apply_claude_oauth_token_file({**parent, **runtime["env"]}, runtime)
                    self.assertEqual(explicit["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-oat01-explicit")

    def test_slot_configured_token_wins_over_inherited_one(self) -> None:
        token_file = self.config_dir.parent / "slot-token"
        token_file.write_text("sk-ant-oat01-from-file\n", encoding="utf-8")
        parent = {"HOME": self._supervisor_home(), "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-parent"}
        slot_env = {"CLAUDE_CONFIG_DIR": str(self.config_dir)}
        with mock.patch.dict(os.environ, parent, clear=True):
            explicit = {**parent, **slot_env, "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-explicit"}
            common.apply_claude_oauth_token_file(
                explicit,
                {"env": {**slot_env, "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-explicit"},
                 "oauth_token_file": str(token_file)},
            )
            self.assertEqual(explicit["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-oat01-explicit")

            # The token file wins on this slot's own profile and on the supervisor's.
            for own_profile in (True, False):
                env = {**parent, **slot_env} if own_profile else dict(parent)
                runtime = {"oauth_token_file": str(token_file)}
                if own_profile:
                    runtime["env"] = slot_env
                common.apply_claude_oauth_token_file(env, runtime)
                self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-oat01-from-file")

            missing = {**parent, **slot_env}
            common.apply_claude_oauth_token_file(
                missing, {"env": slot_env, "oauth_token_file": str(token_file.parent / "absent")}
            )
            self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", missing)

    def _runtime_env(self, copies_dir: Path, **extra: str) -> common.ClaudeRuntimeEnv:
        return common.ClaudeRuntimeEnv(self._env(**extra), login_copies_dir=copies_dir)

    def test_unreadable_copy_record_leaves_the_slot_unsettled_and_not_ready(self) -> None:
        self._write_credentials(
            accessToken="sk-ant-oat01-renewed", refreshToken="new-refresh", expiresAt=self.now_ms + 3_600_000
        )
        copies_dir = self.config_dir.parent / "claude-login-copies"
        copies_dir.mkdir(mode=0o000)
        self.addCleanup(copies_dir.chmod, 0o755)
        runtime = {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-old"}}
        # A copy of an earlier login, or a login of its own: the record that
        # would tell cannot be read, so neither guess reaches a worker.
        env = common.apply_claude_oauth_token_file(self._runtime_env(copies_dir, **runtime["env"]), runtime)
        self.assertTrue(env.login_unsettled)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)
        with mock.patch.object(common, "run_command") as run_command:
            self.assertFalse(common.claude_auth_ready("claude", env=env))
            self.assertFalse(common.claude_auth_ready(None, env=env))
        run_command.assert_not_called()
        self.assertFalse(common.claude_login_launchable(env))

        # The stored login itself still shows a copy without reading the record.
        self._write_credentials(accessToken="sk-ant-oat01-old", refreshToken="old-refresh", expiresAt=self.now_ms - 60_000)
        env = common.apply_claude_oauth_token_file(self._runtime_env(copies_dir, **runtime["env"]), runtime)
        self.assertFalse(env.login_unsettled)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)

    def test_copy_is_recorded_only_by_a_launch_and_a_failed_record_blocks_it(self) -> None:
        self._write_credentials(accessToken="sk-ant-oat01-old", refreshToken="old-refresh", expiresAt=self.now_ms - 60_000)
        runtime = {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-old"}}
        copies_dir = self.config_dir.parent / "runtime" / "claude-login-copies"
        env = common.apply_claude_oauth_token_file(self._runtime_env(copies_dir, **runtime["env"]), runtime)
        # Settling the token writes nothing; the launch records the copy.
        self.assertFalse(copies_dir.parent.exists())
        self.assertIsNotNone(env.login_copy_marker)
        with mock.patch.object(common, "run_command", return_value=self._status()):
            self.assertTrue(common.claude_auth_ready("claude", env=env))
        self.assertFalse(copies_dir.parent.exists())

        for blocked in ("parent", "record"):
            with self.subTest(blocked=blocked):
                if blocked == "parent":
                    copies_dir.parent.mkdir(mode=0o500)
                    restore = copies_dir.parent
                else:
                    copies_dir.parent.chmod(0o755)
                    copies_dir.mkdir(mode=0o500)
                    restore = copies_dir
                try:
                    self.assertFalse(common.claude_login_launchable(env))
                finally:
                    restore.chmod(0o755)
                self.assertEqual(list(copies_dir.iterdir()) if copies_dir.exists() else [], [])

        self.assertTrue(common.claude_login_launchable(env))
        markers = list(copies_dir.iterdir())
        self.assertEqual(len(markers), 1)
        self.assertRegex(markers[0].name, r"^[0-9a-f]{64}$")
        self.assertEqual(markers[0].read_bytes(), b"")
        self.assertIsNone(env.login_copy_marker)

    def test_claude_oauth_refreshable_treats_missing_refresh_expiry_as_valid(self) -> None:
        self.assertTrue(common.claude_oauth_refreshable({"refreshToken": "old-refresh"}))
        self.assertFalse(common.claude_oauth_refreshable({"refreshToken": "  "}))


class RecentTaskActivityTests(unittest.TestCase):
    def test_recent_task_activity_reads_from_tail_without_full_log_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            activity_log = root / "ai-activity-log.jsonl"
            lines = []
            for idx in range(40):
                lines.append(json.dumps({"task_id": f"OTHER-{idx}", "message": f"other-{idx}"}))
            for idx in range(8):
                lines.append(json.dumps({"task_id": "TASK-1", "message": f"match-{idx}"}))
            activity_log.write_text("\n".join(lines) + "\n", encoding="utf-8")

            result = common._recent_task_activity({"paths": {"activity_log": str(activity_log)}}, "TASK-1", limit=3)

        self.assertEqual([entry["message"] for entry in result], ["match-5", "match-6", "match-7"])

    def test_recent_task_activity_ignores_partial_tail_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            activity_log = root / "ai-activity-log.jsonl"
            activity_log.write_text(
                "\n".join(
                    [
                        json.dumps({"task_id": "TASK-1", "message": "older"}),
                        json.dumps({"task_id": "TASK-1", "message": "newer"}),
                    ]
                )
                + '\n{"task_id": "TASK-1", "message": "partial"',
                encoding="utf-8",
            )

            result = common._recent_task_activity({"paths": {"activity_log": str(activity_log)}}, "TASK-1", limit=3)

        self.assertEqual([entry["message"] for entry in result], ["older", "newer"])


if __name__ == "__main__":
    unittest.main()


class GithubCliResolutionTests(unittest.TestCase):
    """One rule for "never prefer the broker shim", in one place.

    It used to be written out five times -- task_finalize.sh (bash, still its own),
    check_pr_merge_eligibility.py, apply_branch_protection.py, ai_status.py and
    github_bus.resolve_gh_binary -- and they had drifted: the first four rejected
    the shim while the fifth preferred it, which is how the GitHub bus became the
    only consumer routed through a shim that could not run.
    """

    def test_path_result_wins_when_it_is_not_the_shim(self) -> None:
        with mock.patch.object(common.shutil, "which", return_value="/usr/bin/gh"):
            self.assertEqual(common.resolve_github_cli(), "/usr/bin/gh")

    def test_a_shim_on_path_is_rejected_for_a_system_path(self) -> None:
        shim = f"/anywhere/{common.GH_BROKER_SHIM_SUFFIX}"
        with (
            mock.patch.object(common.shutil, "which", return_value=shim),
            mock.patch.object(common, "SYSTEM_GH_PATHS", ("/usr/bin/gh",)),
            mock.patch.object(common.os, "access", return_value=True),
        ):
            self.assertEqual(common.resolve_github_cli(), "/usr/bin/gh")

    def test_shim_is_the_last_resort_not_the_preference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shim = root / common.GH_BROKER_SHIM_SUFFIX
            shim.parent.mkdir(parents=True, exist_ok=True)
            shim.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            shim.chmod(0o755)
            with (
                mock.patch.object(common.shutil, "which", return_value=None),
                mock.patch.object(common, "SYSTEM_GH_PATHS", ()),
            ):
                self.assertEqual(common.resolve_github_cli(root), str(shim))

    def test_returns_none_when_nothing_is_installed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(common.shutil, "which", return_value=None),
                mock.patch.object(common, "SYSTEM_GH_PATHS", ()),
            ):
                self.assertIsNone(common.resolve_github_cli(Path(tmp)))

    def test_no_python_caller_still_spells_the_rule_itself(self) -> None:
        """Guard the consolidation: a re-added copy should fail here, not drift."""
        repo = Path(common.ROOT)
        callers = [
            repo / "delivery_toolchain/github/check_pr_merge_eligibility.py",
            repo / "delivery_toolchain/github/apply_branch_protection.py",
            repo / "scripts/ai_status.py",
            repo / ".orchestrator/github_bus.py",
        ]
        for path in callers:
            with self.subTest(caller=path.name):
                if not path.is_file():
                    self.skipTest(f"{path} not present")
                body = path.read_text(encoding="utf-8")
                self.assertNotIn(
                    '"/usr/bin/gh", "/usr/local/bin/gh"',
                    body,
                    f"{path.name} re-spells the system-gh fallback; call "
                    "common.resolve_github_cli instead",
                )


class SupervisorProcessIdentityTests(unittest.TestCase):
    """A wrapper that merely names supervisor.py is not the supervisor.

    ``pid_is_supervisor_process`` used to match any argv element ending in
    ``supervisor.py``, so ``timeout 20s python3 .orchestrator/supervisor.py``
    read as a live supervisor to the watchdog while the singleton guard --
    which already applied the strict rule -- refused to treat it as one. The
    two answers now come from one matcher.
    """

    def test_wrapper_process_is_not_read_as_the_supervisor(self) -> None:
        repo = Path(common.ROOT)
        script = repo / ".orchestrator" / "supervisor.py"
        if not script.is_file():
            self.skipTest("supervisor.py not present")
        process = subprocess.Popen(
            ["timeout", "10", "cat", ".orchestrator/supervisor.py"],
            cwd=str(repo),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            self.assertFalse(common.pid_is_supervisor_process(process.pid, repo))
        finally:
            process.kill()
            process.wait(timeout=10)

    def test_real_supervisor_argv_still_matches(self) -> None:
        self.assertTrue(
            common.cmdline_is_supervisor_process(["python3", "-u", ".orchestrator/supervisor.py", "--verbose"])
        )
        self.assertTrue(common.cmdline_is_supervisor_process([".orchestrator/supervisor.py", "--once"]))

    def test_supervisor_module_reuses_the_common_matcher(self) -> None:
        import supervisor

        self.assertIs(supervisor.cmdline_is_supervisor_process, common.cmdline_is_supervisor_process)


class TaskArchiveSharesHardenedJsonIoTests(unittest.TestCase):
    """The archive used to carry a weaker private copy of the JSON helpers.

    ``common`` imported ``TaskResolver`` from ``task_archive``, so the archive
    sat below ``common`` in the layering and could not import back -- it spelled
    its own ``write_json``/``load_json`` with a plain ``write_text`` and no
    retry. Readers of ``ai-task-archive`` therefore raced a non-atomic writer.
    """

    def setUp(self) -> None:
        import task_archive

        self.task_archive = task_archive
        self.tmp = tempfile.TemporaryDirectory(prefix="pantheon-archive-io-")
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "task.json"

    def test_archive_read_tolerates_a_trailing_comma(self) -> None:
        self.path.write_text('{"id": "T-1",}', encoding="utf-8")
        self.assertEqual(self.task_archive.load_json(self.path), {"id": "T-1"})

    def test_archive_write_leaves_the_previous_document_on_failure(self) -> None:
        self.path.write_text('{"id": "T-1"}\n', encoding="utf-8")
        with mock.patch("common.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.task_archive.write_json(self.path, {"id": "T-2"})
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"id": "T-1"})

    def test_archive_uses_the_canonical_helpers(self) -> None:
        self.assertIs(self.task_archive.write_json, common.write_json)
        self.assertIs(self.task_archive.load_json, common.load_json)


class UtcTimestampParsingTests(unittest.TestCase):
    """One naive-timestamp policy instead of three.

    ``supervisor_watchdog`` read a naive stamp as *local* time, ``github_bus``
    left it naive (so subtracting it from an aware ``now`` raised TypeError)
    and only ``branch_drift_alarms`` assumed UTC. Every writer here emits
    ``Z``, so UTC is the one correct reading.
    """

    def test_naive_timestamp_is_read_as_utc(self) -> None:
        parsed = common.parse_utc_timestamp("2026-08-20T12:00:00")
        self.assertEqual(parsed, datetime(2026, 8, 20, 12, 0, tzinfo=UTC))

    def test_offset_timestamp_is_converted_to_utc(self) -> None:
        parsed = common.parse_utc_timestamp("2026-08-20T20:00:00+08:00")
        self.assertEqual(parsed, datetime(2026, 8, 20, 12, 0, tzinfo=UTC))
        self.assertEqual(parsed.tzinfo, UTC)

    def test_naive_result_can_be_subtracted_from_now(self) -> None:
        # github_bus._parse_iso used to return a naive datetime here, and the
        # caller's `_iso_now_dt() - parsed` raised instead of backing off.
        parsed = common.parse_utc_timestamp("2026-08-20T12:00:00")
        self.assertIsInstance((datetime.now(UTC) - parsed).total_seconds(), float)

    def test_junk_reads_as_no_timestamp_instead_of_raising(self) -> None:
        for value in ("", None, "not-a-date", 17, {}):
            with self.subTest(value=value):
                self.assertIsNone(common.parse_utc_timestamp(value))

    def test_consumers_share_the_canonical_parser(self) -> None:
        import branch_drift_alarms
        import github_bus
        import supervisor_watchdog

        for module in (github_bus, branch_drift_alarms, supervisor_watchdog):
            with self.subTest(module=module.__name__):
                self.assertIs(module.parse_utc_timestamp, common.parse_utc_timestamp)


class ProtectedNativeLaunchTests(unittest.TestCase):
    """The shared native launch for protected tasks, with real Bubblewrap."""

    GUARD = ["guarded/zone"]

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "worktree"
        self.repo.mkdir()
        subprocess.run(["git", "init", "--quiet"], cwd=self.repo, check=True)
        (self.repo / "guarded" / "zone").mkdir(parents=True)
        (self.repo / "guarded" / "zone" / "canary.txt").write_text("synthetic canary\n", encoding="utf-8")
        self.status_file = self.root / "ai-status.json"
        self.config = {"paths": {"status_file": str(self.status_file)}}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _board(self, task: dict | None) -> None:
        self.status_file.write_text(json.dumps({"tasks": [task] if task else []}), encoding="utf-8")

    def test_canonical_protection_must_equal_what_the_lease_prepared(self) -> None:
        self._board({"id": "GUARD-1", "protected_paths": self.GUARD})
        self.assertEqual(common.protected_execution_paths(self.config, "GUARD-1", self.GUARD), tuple(self.GUARD))
        for prepared in (None, ["guarded"], ["guarded/zone", "other"]):
            with self.subTest(prepared=prepared), self.assertRaises(common.worktree_cleanliness.ProtectedExecutionUnavailable):
                common.protected_execution_paths(self.config, "GUARD-1", prepared)
        self._board({"id": "GUARD-1"})
        with self.assertRaises(common.worktree_cleanliness.ProtectedExecutionUnavailable):
            common.protected_execution_paths(self.config, "GUARD-1", self.GUARD)
        self._board(None)
        with self.assertRaises(common.worktree_cleanliness.ProtectedExecutionUnavailable):
            common.protected_execution_paths(self.config, "GUARD-1", self.GUARD)
        self.assertEqual(common.protected_execution_paths(self.config, "GUARD-1", None), ())
        self.assertEqual(common.protected_execution_paths(self.config, None, None), ())

    def test_missing_capability_creates_no_process(self) -> None:
        log_path = self.root / "logs" / "worker.log"
        with (
            mock.patch.object(common.worktree_cleanliness, "BWRAP_BINARY", str(self.root / "no-bwrap")),
            mock.patch.object(common.subprocess, "Popen", wraps=subprocess.Popen) as popen,
            self.assertRaises(common.worktree_cleanliness.ProtectedExecutionUnavailable),
        ):
            common.spawn_background_process(
                ["true"], cwd=self.repo, log_path=log_path, run_id="guard-run", protected_paths=self.GUARD
            )
        # Only metadata/probe helpers ran; the worker runner never started.
        launched = [call.args[0] for call in popen.call_args_list]
        self.assertFalse(any("worker_runner.py" in " ".join(map(str, argv)) for argv in launched), launched)
        self.assertFalse(log_path.exists())

    def test_protected_runner_is_sandboxed_and_cancellation_leaves_no_orphan(self) -> None:
        import os
        import signal
        import time

        # The workspace is the only writable checkout inside the sandbox.
        pid_file = self.repo / "child.pid"
        log_path = self.root / "logs" / "worker.log"
        process, _ = common.spawn_background_process(
            [
                "sh",
                "-c",
                f"cat guarded/zone/canary.txt; echo $$ > {pid_file}; exec sleep 120",
            ],
            cwd=self.repo,
            log_path=log_path,
            run_id="guard-run",
            protected_paths=self.GUARD,
        )
        self.addCleanup(lambda: process.poll() is None and process.kill())
        deadline = time.monotonic() + 30
        while not pid_file.exists() and time.monotonic() < deadline and process.poll() is None:
            time.sleep(0.05)
        self.assertTrue(pid_file.exists(), log_path.read_text(encoding="utf-8"))
        child = int(pid_file.read_text(encoding="utf-8").strip())
        self.assertEqual(Path(f"/proc/{process.pid}/exe").resolve().name, "bwrap")

        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=30)
        deadline = time.monotonic() + 10
        alive = True
        while alive and time.monotonic() < deadline:
            try:
                os.kill(child, 0)
                stat_line = Path(f"/proc/{child}/stat").read_text(encoding="utf-8")
                alive = stat_line.split(")")[-1].split()[0] != "Z"
            except (ProcessLookupError, FileNotFoundError):
                alive = False
            if alive:
                time.sleep(0.05)
        self.assertFalse(alive, f"sandboxed child {child} outlived its cancelled launcher")
        self.assertNotIn("synthetic canary", log_path.read_text(encoding="utf-8"))

    def test_snapshot_carries_protected_paths(self) -> None:
        schema = {"task_id_field": "id", "status_field": "status", "assignee_field": "owner", "reviewer_field": "reviewer"}
        snapshot = common.snapshot_task({"id": "GUARD-1", "protected_paths": self.GUARD}, schema)
        self.assertEqual(snapshot["protected_paths"], self.GUARD)


class ActivityLogRotationTests(unittest.TestCase):
    def test_activity_log_archive_dir_follows_log_path_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            status_root = Path(tmpdir) / "status"
            log_path = status_root / "ai-activity-log.jsonl"
            self.assertEqual(
                common.activity_log_archive_dir(log_path),
                status_root / common.ACTIVITY_LOG_ARCHIVE_SUBDIR,
            )

    def test_split_root_rotation_uses_canonical_archive_and_preserves_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            status_root = base / "status"
            runtime_root = base / "runtime"
            (status_root / ".orchestrator").mkdir(parents=True)
            runtime_root.mkdir(parents=True)
            (status_root / ".orchestrator" / "config.json").write_text(
                json.dumps({"paths": {"activity_log": "ai-activity-log.jsonl"}}),
                encoding="utf-8",
            )
            canonical_archive_dir = common.activity_log_archive_dir(status_root / "ai-activity-log.jsonl")
            canonical_archive_dir.mkdir(parents=True, exist_ok=True)
            existing_canonical = canonical_archive_dir / "ai-activity-log-20261220T120000Z.jsonl.gz"
            existing_canonical_payload = {"type": "assign", "task_id": "REG-001", "message": "pre-existing"}
            with gzip.open(existing_canonical, "wt", encoding="utf-8") as handle:
                handle.write(json.dumps(existing_canonical_payload) + "\n")
            existing_canonical_bytes = existing_canonical.read_bytes()

            runtime_archive_dir = runtime_root / common.ACTIVITY_LOG_ARCHIVE_SUBDIR
            runtime_archive_dir.mkdir(parents=True, exist_ok=True)
            existing_runtime = runtime_archive_dir / "ai-activity-log-20261220T120000Z.jsonl.gz"
            existing_runtime_bytes = gzip.compress(b'{"type":"unrelated"}\n')
            existing_runtime.write_bytes(existing_runtime_bytes)

            log_path = status_root / "ai-activity-log.jsonl"
            log_path.write_text(json.dumps({"type": "submit", "task_id": "REG-001"}) + "\n", encoding="utf-8")

            fixed_now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
            env_patch = {k: v for k, v in os.environ.items() if k not in {
                common.CONFIG_PATH_ENV_VAR,
                common.LEGACY_CONFIG_PATH_ENV_VAR,
            }}
            with (
                mock.patch.dict(os.environ, env_patch, clear=True),
                mock.patch.object(common, "ROOT", runtime_root),
                mock.patch.object(common, "ACTIVITY_LOG_ROTATE_BYTES_DEFAULT", 1),
                mock.patch.object(common, "datetime", wraps=datetime) as mock_dt,
            ):
                mock_dt.now.return_value = fixed_now
                config = common.load_config_for_status_root(status_root)
                self.assertEqual(Path(config["paths"]["activity_log"]), log_path)
                common.write_activity_log(config, {"type": "approve", "task_id": "REG-001"})

            self.assertEqual(existing_canonical.read_bytes(), existing_canonical_bytes)
            collision_archive = canonical_archive_dir / "ai-activity-log-20261220T120000Z-1.jsonl.gz"
            self.assertTrue(collision_archive.exists())
            with gzip.open(collision_archive, "rt", encoding="utf-8") as handle:
                rotated_entries = [json.loads(line) for line in handle if line.strip()]
            self.assertEqual(rotated_entries, [{"type": "submit", "task_id": "REG-001"}])

            self.assertEqual(list(runtime_archive_dir.iterdir()), [existing_runtime])
            self.assertEqual(existing_runtime.read_bytes(), existing_runtime_bytes)

            active_entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(active_entries), 1)
            self.assertEqual(active_entries[0]["type"], "approve")
            self.assertEqual(active_entries[0]["task_id"], "REG-001")
