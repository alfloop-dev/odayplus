from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

THIS_DIR = Path(__file__).resolve().parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))
SCRIPTS_DIR = THIS_DIR.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import common
import provider_permissions
from adapters.base import BaseAdapter, DeliveryCapability, DeliveryRequest
from adapters.claude_cli import LOGIN_RECORD_HELD_BACK, LOGIN_STATUS_UNANSWERED, ClaudeCLIAdapter
from adapters.codex import CodexAdapter
from adapters.file_inbox import FileInboxAdapter
from common import delivery_runtime_env


def isolate_claude_profile(test: unittest.TestCase) -> Path:
    """Point this process at an empty home, so no test reads the user's login."""
    tmp = tempfile.TemporaryDirectory()
    test.addCleanup(tmp.cleanup)
    env = mock.patch.dict(os.environ, {"HOME": tmp.name}, clear=False)
    env.start()
    test.addCleanup(env.stop)
    for key in ("CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"):
        os.environ.pop(key, None)
    return Path(tmp.name)


class AdapterFallbackPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        isolate_claude_profile(self)

    def test_delivery_runtime_env_registers_authorized_actor_and_preserves_existing_extras(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            workspace = root / "task-worktree"
            status_root = root / "supervisor-root"
            with mock.patch.dict(
                os.environ,
                {"AI_STATUS_EXTRA_AGENTS": "FleetAuditor,Codex"},
                clear=False,
            ):
                env = delivery_runtime_env(
                    {"paths": {"status_file": str(status_root / "ai-status.json")}},
                    {
                        "workspace_path": str(workspace),
                        "status_root": str(status_root),
                        "target_display_name": "Codex",
                        "materialized_context_files": ["AI_COLLABORATION_GUIDE.md", "docs/source.md"],
                    },
                )

        self.assertEqual(env["AI_NAME"], "Codex")
        self.assertEqual(env["AI_STATUS_EXTRA_AGENTS"], "FleetAuditor,Codex")
        self.assertEqual(env["PANTHEON_WORKTREE_ROOT"], str(workspace))
        self.assertEqual(env["PANTHEON_STATUS_ROOT"], str(status_root))
        self.assertEqual(env["ORCH_STATUS_ROOT"], str(status_root))
        self.assertEqual(
            json.loads(env["ORCH_MATERIALIZED_CONTEXT_PATHS"]),
            ["AI_COLLABORATION_GUIDE.md", "docs/source.md"],
        )

    def test_codex_alias_sets_agent_identity_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "agents": {
                    "codex2": {
                        "id": "codex2",
                        "display_name": "Codex2",
                        "provider": "codex2",
                        "adapter": "codex",
                    }
                },
                "providers": {
                    "codex2": {
                        "codex": {
                            "cli": "codex",
                            "api_key_env": "OPENAI_API_KEY_CODEX2",
                            "codex_home": "~/.codex2",
                        }
                    }
                },
            }
            request = DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
                task_id="T-REVIEW",
                reason="review_ready_dispatch",
            )
            adapter = CodexAdapter(config=config, provider_capabilities={})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "OPENAI_API_KEY_CODEX2": "codex2-key",
                        "CODEX_THREAD_ID": "parent-thread",
                        "CODEX_SESSION_ID": "parent-session",
                    },
                    clear=False,
                ),
                mock.patch("adapters.codex.command_exists", return_value="codex"),
                mock.patch("adapters.base.spawn_background_process", return_value=(fake_process, Path("/tmp/codex2.log"))) as spawn,
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(env["AI_NAME"], "Codex2")
        self.assertEqual(env["ORCH_AGENT_ID"], "codex2")
        self.assertEqual(env["ORCH_PROVIDER"], "codex2")
        self.assertEqual(env["ORCH_TASK_ID"], "T-REVIEW")
        self.assertEqual(env["ORCH_REASON"], "review_ready_dispatch")
        self.assertEqual(env["OPENAI_API_KEY"], "codex2-key")
        self.assertEqual(env["CODEX_HOME"], os.path.expanduser("~/.codex2"))
        self.assertNotIn("CODEX_THREAD_ID", env)
        self.assertNotIn("CODEX_SESSION_ID", env)

    def test_codex_model_setting_is_passed_to_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "agents": {
                    "codex2": {
                        "id": "codex2",
                        "display_name": "Codex2",
                        "provider": "codex2",
                        "adapter": "codex",
                    }
                },
                "providers": {
                    "codex2": {
                        "codex": {
                            "cli": "codex",
                            "model": "codex-5.3-spark",
                        }
                    }
                },
            }
            request = DeliveryRequest(
                agent_id="codex2",
                provider="codex2",
                delivery_mode="codex",
                message="wake",
            )
            adapter = CodexAdapter(config=config, provider_capabilities={})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch("adapters.codex.command_exists", return_value="codex"),
                mock.patch(
                    "adapters.base.spawn_background_process",
                    return_value=(fake_process, Path("/tmp/codex2.log")),
                ),
            ):
                result = adapter.deliver(request)

            self.assertTrue(result.ok)
            self.assertIn("--model", result.command)
            self.assertEqual(
                result.command[result.command.index("--model") + 1],
                "gpt-5.3-codex-spark",
            )

    def test_codex_without_api_key_env_does_not_inherit_parent_openai_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "agents": {
                    "codex2": {
                        "id": "codex2",
                        "display_name": "Codex2",
                        "provider": "codex2",
                        "adapter": "codex",
                    }
                },
                "providers": {
                    "codex2": {
                        "codex": {
                            "cli": "codex",
                            "codex_home": "~/.codex2",
                        }
                    }
                },
            }
            request = DeliveryRequest(agent_id="codex2", provider="codex2", delivery_mode="codex", message="wake")
            adapter = CodexAdapter(config=config, provider_capabilities={})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch.dict(os.environ, {"OPENAI_API_KEY": "parent-key", "CODEX_THREAD_ID": "parent-thread"}, clear=False),
                mock.patch("adapters.codex.command_exists", return_value="codex"),
                mock.patch("adapters.base.spawn_background_process", return_value=(fake_process, Path("/tmp/codex2.log"))) as spawn,
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(env["CODEX_HOME"], os.path.expanduser("~/.codex2"))
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("CODEX_THREAD_ID", env)

    def test_codex_uses_request_workspace_and_status_root_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            workspace = root / "worktree"
            status_root = root / "status-root"
            config = {
                "paths": {"status_file": str(status_root / "ai-status.json")},
                "agents": {"codex": {"id": "codex", "display_name": "Codex", "provider": "codex", "adapter": "codex"}},
                "providers": {"codex": {"codex": {"cli": "codex"}}},
            }
            request = DeliveryRequest(
                agent_id="codex",
                provider="codex",
                delivery_mode="codex",
                message="wake",
                metadata={
                    "workspace_path": str(workspace),
                    "status_root": str(status_root),
                },
            )
            adapter = CodexAdapter(config=config, provider_capabilities={})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch("adapters.codex.command_exists", return_value="codex"),
                mock.patch("adapters.base.spawn_background_process", return_value=(fake_process, root / "codex.log")) as spawn,
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        self.assertEqual(result.command[result.command.index("-C") + 1], str(workspace))
        self.assertEqual(spawn.call_args.kwargs["cwd"], workspace)
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(env["PANTHEON_WORKTREE_ROOT"], str(workspace))
        self.assertEqual(env["PANTHEON_STATUS_ROOT"], str(status_root))
        self.assertEqual(env["ORCH_STATUS_ROOT"], str(status_root))
        self.assertEqual(env["ORCH_WORKSPACE_PATH"], str(workspace))

    def _protected_codex(self, root: Path, *, canonical: list[str] | None, prepared: list[str] | None):
        workspace = root / "worktree"
        workspace.mkdir()
        subprocess.run(["git", "init", "--quiet"], cwd=workspace, check=True)
        status_root = root / "status-root"
        # The fleet root has the protected path's parent, as a real checkout does.
        (status_root / "guarded").mkdir(parents=True)
        task = {"id": "GUARD-ADAPT-1"}
        if canonical is not None:
            task["protected_paths"] = canonical
        (status_root / "ai-status.json").write_text(json.dumps({"tasks": [task]}), encoding="utf-8")
        config = {
            "paths": {"status_file": str(status_root / "ai-status.json")},
            "agents": {"codex": {"id": "codex", "display_name": "Codex", "provider": "codex", "adapter": "codex"}},
            "providers": {"codex": {"codex": {"cli": "codex"}}},
        }
        metadata = {"workspace_path": str(workspace), "status_root": str(status_root)}
        if prepared is not None:
            metadata["protected_paths"] = prepared
        request = DeliveryRequest(
            agent_id="codex",
            provider="codex",
            delivery_mode="codex",
            message="wake",
            task_id="GUARD-ADAPT-1",
            metadata=metadata,
        )
        return CodexAdapter(config=config, provider_capabilities={}), request, workspace, status_root

    def test_protected_launch_passes_canonical_policy_to_the_shared_spawn(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            adapter, request, workspace, status_root = self._protected_codex(
                Path(tmpdir), canonical=["guarded/zone"], prepared=["guarded/zone"]
            )
            fake_process = mock.Mock(pid=4321)
            with (
                mock.patch("adapters.codex.command_exists", return_value="codex"),
                mock.patch("adapters.base.spawn_background_process", return_value=(fake_process, None)) as spawn,
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        self.assertEqual(spawn.call_args.kwargs["protected_paths"], ("guarded/zone",))
        self.assertEqual(spawn.call_args.kwargs["protected_alias_roots"], (status_root,))
        self.assertEqual(result.metadata["protected_execution"], "bwrap")

    def test_policy_drift_or_missing_sandbox_refuses_without_a_pid(self) -> None:
        for canonical, prepared in ((["guarded/zone"], None), (None, ["guarded/zone"]), (["guarded"], ["guarded/zone"])):
            with self.subTest(canonical=canonical, prepared=prepared), tempfile.TemporaryDirectory() as tmpdir:
                adapter, request, _workspace, _status = self._protected_codex(
                    Path(tmpdir), canonical=canonical, prepared=prepared
                )
                with (
                    mock.patch("adapters.codex.command_exists", return_value="codex"),
                    mock.patch("adapters.base.spawn_background_process") as spawn,
                ):
                    result = adapter.deliver(request)
                self.assertFalse(result.ok)
                self.assertIsNone(result.pid)
                self.assertIn("Protected execution refused", result.error or "")
                spawn.assert_not_called()
        with tempfile.TemporaryDirectory() as tmpdir:
            adapter, request, _workspace, _status = self._protected_codex(
                Path(tmpdir), canonical=["guarded/zone"], prepared=["guarded/zone"]
            )
            with (
                mock.patch("adapters.codex.command_exists", return_value="codex"),
                mock.patch.object(common.worktree_cleanliness, "BWRAP_BINARY", str(Path(tmpdir) / "absent-bwrap")),
            ):
                result = adapter.deliver(request)
        self.assertFalse(result.ok)
        self.assertIsNone(result.pid)
        self.assertIn("not installed", result.error or "")

    def _inbox_case(self, root: Path, canonical, prepared):
        workspace = root / "worktree"
        workspace.mkdir()
        task = {"id": "GUARD-INBOX-1"}
        if canonical is not None:
            task["protected_paths"] = canonical
        status_file = root / "ai-status.json"
        status_file.write_text(json.dumps({"tasks": [task]}), encoding="utf-8")
        config = {
            "paths": {"status_file": str(status_file)},
            "providers": {"claude": {"allow_inbox_fallback": True, "runtime": {"cli": "claude"}}},
        }
        metadata = {"workspace_path": str(workspace)}
        if prepared is not None:
            metadata["protected_paths"] = prepared
        request = DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude_cli",
            message="wake",
            task_id="GUARD-INBOX-1",
            metadata=metadata,
        )
        return config, request, workspace / ".llm-inbox" / "claude.md"

    def _inbox_routes(self, config, request):
        capability = DeliveryCapability(
            adapter="antigravity",
            supported=False,
            requires_manual_confirmation=False,
            can_auto_deliver=False,
            can_auto_approve_edits=False,
            delivery_mode="antigravity",
            verified="no",
            notes="CLI unavailable",
        )

        def claude_fallback():
            with (
                mock.patch("adapters.claude_cli.configured_provider_binary", return_value=None),
                mock.patch("adapters.claude_cli.claude_auth_ready", return_value=False),
            ):
                return ClaudeCLIAdapter(config=config, provider_capabilities={}).deliver(request)

        def shared_unavailable():
            return BaseAdapter(config=config, provider_capabilities={}).unavailable_or_inbox(
                request, capability, mode="antigravity", target="Agy", allow_inbox_fallback=True
            )

        def direct_inbox():
            return FileInboxAdapter(config=config, provider_capabilities={}).deliver(request)

        return {"claude": claude_fallback, "shared": shared_unavailable, "direct": direct_inbox}

    def test_every_inbox_route_still_delivers_for_unprotected_tasks(self) -> None:
        for route in ("claude", "shared", "direct"):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as tmpdir:
                config, request, inbox = self._inbox_case(Path(tmpdir), None, None)
                result = self._inbox_routes(config, request)[route]()
                self.assertTrue(result.ok, result.error)
                self.assertEqual(result.mode, "file_inbox")
                self.assertTrue(inbox.is_file())

    def test_isolated_inbox_deliveries_survive_handoff_on_the_original_branch(self) -> None:
        from worker_workspace import _refresh_reused_worker_worktree

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config, request, _ = self._inbox_case(root, None, None)
            repo = Path(request.metadata["workspace_path"])
            worktree = root / "leased"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            git = ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
            subprocess.run([*git, "commit", "-qm", "base", "--allow-empty"], check=True)
            base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
            subprocess.run([*git, "worktree", "add", "-qb", "task/inbox", str(worktree)], check=True)
            request.metadata.update(workspace_mode="isolated_worktree", workspace_path=str(worktree))
            config["providers"]["claude"]["file_inbox"] = {"path": ".llm-inbox/claude.md", "open_in_vscode": True}

            deliveries = []
            with mock.patch("adapters.file_inbox.command_exists", return_value=True):
                for slot, route in (("claude_slot_1", "claude"), ("claude_slot_2", "shared"), ("claude", "direct")):
                    request.agent_id = slot
                    config.setdefault("agents", {})[slot] = {"provider": "claude"}
                    request.message = f"Wake through {route}"
                    with mock.patch("adapters.file_inbox.subprocess.Popen") as ide:
                        result = self._inbox_routes(config, request)[route]()
                    self.assertTrue(result.ok, result.error)
                    path = Path(result.payload_path)
                    self.assertEqual(ide.call_args.args[0], ["code", "-r", str(path)])
                    self.assertEqual(ide.call_args.kwargs["cwd"], str(worktree))
                    self.assertIn(result.run_id, path.parts)
                    self.assertEqual(path.name, "claude.md")
                    self.assertFalse(path.is_relative_to(worktree))
                    deliveries.append((path, request.message))

            self.assertEqual(len({path for path, _ in deliveries}), 3)
            for path, message in deliveries:
                self.assertIn(message, path.read_text())
            clean, detail = _refresh_reused_worker_worktree(repo, worktree, base, "task/inbox")
            self.assertTrue(clean, detail)
            head = subprocess.check_output(["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True).strip()
            self.assertEqual(head, base)

    def test_native_inbox_run_replacement_preserves_payloads_and_releases_original_branch(self) -> None:
        import runtime_state
        import supervisor
        from worker_workspace import _refresh_reused_worker_worktree

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config, request, _ = self._inbox_case(root, None, None)
            config["paths"].update(
                state_file=str(root / ".orchestrator" / "state.json"),
                activity_log=str(root / "activity.jsonl"),
            )
            repo = Path(request.metadata["workspace_path"])
            worktree = root / "leased"
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            git = ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
            subprocess.run([*git, "commit", "-qm", "base", "--allow-empty"], check=True)
            subprocess.run([*git, "worktree", "add", "-qb", "task/inbox", str(worktree)], check=True)
            request.metadata.update(
                workspace_mode="isolated_worktree", workspace_path=str(worktree), workspace_branch="task/inbox"
            )
            request.context_files = ["AI_COLLABORATION_GUIDE.md"]
            config["providers"]["claude"]["file_inbox"] = {"path": ".llm-inbox/claude.md"}
            state = {"workers": {}, "queue": {"events": {"local-wake": {"status": "queued"}}}}
            runs = []
            for index, slot in enumerate(("claude_slot_1", "claude_slot_2")):
                request.agent_id = slot
                config.setdefault("agents", {})[slot] = {
                    "provider": "claude", "adapter": "file_inbox", "display_name": slot
                }
                request.message = f"Native wake for {slot}"
                if runs:
                    old = state["workers"][runs[0][0]]
                    runtime_state._reset_queue_record_for_redispatch(
                        state["queue"]["events"]["local-wake"], reason="fixture redispatch"
                    )
                    self.assertTrue(supervisor.supersede_worker_without_queue_event(config, state, old))
                    self.assertEqual(old["status"], "superseded")
                    # The next lease must use the original branch, even as its
                    # immutable cycle base advances. No inbox cleanup is needed.
                    subprocess.run([*git, "commit", "-qm", "next base", "--allow-empty"], check=True)
                base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
                clean, detail = _refresh_reused_worker_worktree(repo, worktree, base, "task/inbox")
                self.assertTrue(clean, detail)
                ok, run_id, result = supervisor.start_worker_for_request(
                    config, state, {}, request, queue_event_id="local-wake",
                    attempt_count=index + 1, event_id_for_log="local-wake",
                )
                self.assertTrue(ok, result)
                worker = state["workers"][run_id]
                self.assertEqual(worker["status"], "manual_pending")
                self.assertEqual(worker["agent_id"], slot)
                self.assertEqual(result["target"], slot)
                self.assertEqual(worker["payload_path"], result["payload_path"])
                path = Path(worker["payload_path"])
                self.assertFalse(path.is_relative_to(worktree))
                body = path.read_bytes()
                self.assertIn(request.message.encode(), body)
                self.assertIn(b"`AI_COLLABORATION_GUIDE.md`", body)
                runs.append((run_id, path, hashlib.sha256(body).hexdigest()))
                state["queue"]["events"]["local-wake"].update(
                    status="manual_pending", run_id=run_id, lease_owner=run_id
                )
                runtime_state.save_runtime_state(config, state)

            persisted = json.loads(Path(config["paths"]["state_file"]).read_text())
            self.assertEqual(persisted["workers"][runs[0][0]]["status"], "superseded")
            self.assertEqual(persisted["queue"]["events"]["local-wake"]["run_id"], runs[1][0])
            self.assertNotEqual(runs[0][1], runs[1][1])
            for run_id, path, digest in runs:
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
                self.assertEqual(persisted["workers"][run_id]["payload_path"], str(path))
            activity = [json.loads(line) for line in Path(config["paths"]["activity_log"]).read_text().splitlines()]
            self.assertEqual(
                [entry["payload_path"] for entry in activity if entry["type"] == "worker_started"],
                [str(path) for _, path, _ in runs],
            )
            self.assertEqual(subprocess.check_output(["git", "-C", str(worktree), "status", "--porcelain"]), b"")
            self.assertEqual(subprocess.check_output(["git", "-C", str(worktree), "branch", "--show-current"], text=True).strip(), "task/inbox")
            self.assertEqual(subprocess.check_output(["git", "-C", str(worktree), "rev-parse", "HEAD"], text=True).strip(), base)
            # Ordinary user dirt and an unrelated repository still refuse.
            (worktree / "user-work.txt").write_text("keep me")
            clean, _ = _refresh_reused_worker_worktree(repo, worktree, base, "task/inbox")
            self.assertFalse(clean)
            self.assertEqual((worktree / "user-work.txt").read_text(), "keep me")
            foreign = root / "foreign"
            subprocess.run(["git", "init", "-q", str(foreign)], check=True)
            clean, detail = _refresh_reused_worker_worktree(foreign, worktree, base, "task/inbox")
            self.assertFalse(clean)
            self.assertIn("wrong_worktree", detail)

    def test_concurrent_standard_mailboxes_keep_each_delivery_and_recipient(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config, request, _ = self._inbox_case(Path(tmpdir), None, None)
            worktree = Path(request.metadata["workspace_path"])
            request.metadata["workspace_mode"] = "isolated_worktree"
            config["agents"] = {"claude_slot_1": {"provider": "claude", "display_name": "First slot"}}
            config["providers"]["claude"]["file_inbox"] = {"path": ".llm-inbox/claude.md"}
            adapter = FileInboxAdapter(config=config, provider_capabilities={})
            requests = [DeliveryRequest(
                agent_id="claude_slot_1", provider="claude", delivery_mode="file_inbox",
                message=f"Concurrent wake {index}", task_id=request.task_id, metadata=dict(request.metadata),
            ) for index in range(2)]
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(adapter.deliver, requests))
            self.assertEqual(len({result.run_id for result in results}), 2)
            self.assertEqual(len({result.payload_path for result in results}), 2)
            for item, result in zip(requests, results, strict=True):
                self.assertTrue(result.ok, result.error)
                self.assertEqual(result.target, "First slot")
                self.assertIn(item.message, Path(result.payload_path).read_text())
            self.assertEqual(list(worktree.iterdir()), [])

    def test_isolated_inbox_preserves_explicit_custom_mailboxes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config, request, _ = self._inbox_case(root, None, None)
            worktree = Path(request.metadata["workspace_path"])
            request.metadata["workspace_mode"] = "isolated_worktree"
            config["providers"]["claude"]["file_inbox"] = {"path": str(root / "external.md")}
            deliver = self._inbox_routes(config, request)["direct"]
            external = deliver()
            self.assertTrue(external.ok, external.error)
            self.assertEqual(Path(external.payload_path), root / "external.md")
            self.assertTrue(Path(external.payload_path).is_file())
            for target in ("custom.md", str(worktree / "custom.md"), ".llm-inbox/custom.md"):
                with self.subTest(target=target):
                    config["providers"]["claude"]["file_inbox"]["path"] = target
                    result = deliver()
                    self.assertTrue(result.ok, result.error)
                    self.assertEqual(Path(result.payload_path), worktree / target)
                    self.assertIn(request.message, Path(result.payload_path).read_text())

    def test_isolated_mailbox_selection_keeps_existing_precedence(self) -> None:
        cases = (
            (None, {}, "claude_slot_1.md"),
            (None, {"path": ".llm-inbox/claude.md"}, "claude.md"),
            (None, {"path": "custom.md", "agent_paths": {"claude_slot_1": ".llm-inbox/claude_slot_1.md"}}, "claude_slot_1.md"),
            (".llm-inbox/claude.md", {"path": "custom.md", "agent_paths": {"claude_slot_1": "mapped.md"}}, "claude.md"),
        )
        for agent_path, settings, filename in cases:
            with self.subTest(agent_path=agent_path, settings=settings), tempfile.TemporaryDirectory() as tmpdir:
                config, request, _ = self._inbox_case(Path(tmpdir), None, None)
                request.agent_id = "claude_slot_1"
                request.metadata["workspace_mode"] = "isolated_worktree"
                config["agents"] = {"claude_slot_1": {"provider": "claude", "file_inbox_path": agent_path}}
                config["providers"]["claude"]["file_inbox"] = settings
                result = FileInboxAdapter(config=config, provider_capabilities={}).deliver(request)
                self.assertTrue(result.ok, result.error)
                self.assertEqual(Path(result.payload_path).name, filename)
                self.assertIn(result.run_id, Path(result.payload_path).parts)
                self.assertEqual(list(Path(request.metadata["workspace_path"]).iterdir()), [])

    def test_isolated_delivery_does_not_overwrite_or_delete_a_previous_fixed_mailbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config, request, inbox = self._inbox_case(Path(tmpdir), None, None)
            adapter = FileInboxAdapter(config=config, provider_capabilities={})
            previous = adapter.deliver(request)
            self.assertTrue(previous.ok, previous.error)
            self.assertEqual(Path(previous.payload_path), inbox)
            original = inbox.read_bytes()
            request.metadata["workspace_mode"] = "isolated_worktree"
            request.message = "A later isolated wake"
            result = adapter.deliver(request)
            self.assertTrue(result.ok, result.error)
            self.assertNotEqual(result.payload_path, previous.payload_path)
            self.assertEqual(inbox.read_bytes(), original)
            self.assertIn(request.message, Path(result.payload_path).read_text())

    def test_isolated_standard_inbox_refuses_a_runtime_directory_inside_the_leased_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config, request, _ = self._inbox_case(Path(tmpdir), None, None)
            worktree = Path(request.metadata["workspace_path"])
            config["paths"]["state_file"] = str(worktree / "state.json")
            request.metadata["workspace_mode"] = "isolated_worktree"
            result = self._inbox_routes(config, request)["direct"]()
            self.assertFalse(result.ok)
            self.assertIn("isolated worktree", result.error)
            self.assertIsNone(result.payload_path)
            self.assertEqual(list(worktree.iterdir()), [])

    def test_isolated_protected_task_writes_no_runtime_mailbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            config, request, _ = self._inbox_case(Path(tmpdir), ["guarded/zone"], ["guarded/zone"])
            request.metadata["workspace_mode"] = "isolated_worktree"
            result = self._inbox_routes(config, request)["claude"]()
            self.assertFalse(result.ok)
            self.assertIsNone(result.payload_path)
            self.assertFalse(common.worker_runtime_paths(config, "probe")["status_path"].parents[1].exists())

    def test_protected_malformed_or_drifted_tasks_never_reach_an_inbox_file(self) -> None:
        cases = {
            "protected": (["guarded/zone"], ["guarded/zone"]),
            "malformed": ("guarded/zone", None),
            "drift_loss": (["guarded/zone"], None),
            "drift_snapshot_only": (None, ["guarded/zone"]),
        }
        for label, (canonical, prepared) in cases.items():
            for route in ("claude", "shared", "direct"):
                with (
                    self.subTest(case=label, route=route),
                    tempfile.TemporaryDirectory() as tmpdir,
                    mock.patch("adapters.file_inbox.subprocess.Popen") as popen,
                ):
                    config, request, inbox = self._inbox_case(Path(tmpdir), canonical, prepared)
                    result = self._inbox_routes(config, request)[route]()
                    self.assertFalse(result.ok)
                    self.assertIn("Inbox delivery refused", result.error or "")
                    self.assertFalse(inbox.exists())
                    self.assertFalse(inbox.parent.exists())
                    popen.assert_not_called()

    def test_claude_can_disable_inbox_fallback(self) -> None:
        config = {
            "providers": {
                "claude": {
                    "allow_inbox_fallback": False,
                    "runtime": {"cli": "claude"},
                }
            }
        }
        request = DeliveryRequest(agent_id="claude", provider="claude", delivery_mode="claude_cli", message="wake")
        adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
        with (
            mock.patch("adapters.claude_cli.configured_provider_binary", return_value=None),
            mock.patch("adapters.claude_cli.claude_auth_ready", return_value=False),
        ):
            result = adapter.deliver(request)
        self.assertFalse(result.ok)
        self.assertFalse(result.manual_confirmation_required)
        self.assertEqual(result.mode, "claude_cli")

    def test_claude_alias_uses_provider_specific_home_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            gh_config = root / ".config" / "gh"
            gh_config.mkdir(parents=True)
            config = {
                "agents": {
                    "claude2": {
                        "id": "claude2",
                        "display_name": "Claude2",
                        "provider": "claude2",
                        "adapter": "claude_cli",
                    }
                },
                "paths": {
                    "status_file": "ai-status.json",
                    "claude_mcp_config": ".orchestrator/claude-approval-broker.mcp.json",
                },
                "providers": {
                    "claude2": {
                        "allow_inbox_fallback": False,
                        "runtime": {
                            "cli": ".orchestrator/bin/claude",
                            "home": "~/.claude2",
                            "output_format": "stream-json",
                            "include_hook_events": True,
                        },
                    }
                },
            }
            request = DeliveryRequest(agent_id="claude2", provider="claude2", delivery_mode="claude_cli", message="wake")
            adapter = ClaudeCLIAdapter(
                config=config,
                provider_capabilities={"providers": {"claude": {"supports_auto_approve": True}}},
            )
            fake_process = mock.Mock(pid=1234)
            with (
                mock.patch.dict(
                    os.environ,
                    {"HOME": str(root), "XDG_CONFIG_HOME": str(root / ".config"), "GH_CONFIG_DIR": ""},
                    clear=False,
                ),
                mock.patch("adapters.claude_cli.configured_provider_binary", return_value=".orchestrator/bin/claude"),
                mock.patch("adapters.claude_cli.claude_auth_ready", return_value=True),
                mock.patch(
                    "adapters.base.spawn_background_process",
                    return_value=(fake_process, Path("/tmp/claude2.log")),
                ) as spawn,
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(env["HOME"], str(root / ".claude2"))
        self.assertEqual(env["GH_CONFIG_DIR"], str(gh_config))
        self.assertEqual(env["ORCH_PROVIDER"], "claude2")
        self.assertIn("--permission-mode", result.command)

    def test_claude_runtime_loads_oauth_token_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            token_file = root / "claude-token"
            token_file.write_text("sk-ant-oat01-test-token\n", encoding="utf-8")
            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "providers": {
                    "claude": {
                        "allow_inbox_fallback": False,
                        "runtime": {
                            "cli": ".orchestrator/bin/claude",
                            "oauth_token_file": str(token_file),
                            "output_format": "stream-json",
                            "include_hook_events": True,
                        },
                    }
                },
            }
            request = DeliveryRequest(agent_id="claude", provider="claude", delivery_mode="claude_cli", message="wake")
            adapter = ClaudeCLIAdapter(config=config, provider_capabilities={"providers": {"claude": {"supports_auto_approve": True}}})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch("adapters.claude_cli.configured_provider_binary", return_value=".orchestrator/bin/claude"),
                mock.patch("adapters.claude_cli.claude_auth_ready", return_value=True),
                mock.patch("adapters.base.spawn_background_process", return_value=(fake_process, root / "claude.log")) as spawn,
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        env = spawn.call_args.kwargs["env"]
        self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "sk-ant-oat01-test-token")

    def test_claude_worker_uses_configured_model_and_effort(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "providers": {
                    "claude": {
                        "allow_inbox_fallback": False,
                        "runtime": {
                            "cli": ".orchestrator/bin/claude",
                            "model": "sonnet",
                            "effort": "medium",
                            "output_format": "stream-json",
                            "include_hook_events": True,
                        },
                    }
                },
            }
            request = DeliveryRequest(agent_id="claude", provider="claude", delivery_mode="claude_cli", message="wake")
            adapter = ClaudeCLIAdapter(config=config, provider_capabilities={"providers": {"claude": {"supports_auto_approve": True}}})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch("adapters.claude_cli.configured_provider_binary", return_value=".orchestrator/bin/claude"),
                mock.patch("adapters.claude_cli.claude_auth_ready", return_value=True),
                mock.patch("adapters.base.spawn_background_process", return_value=(fake_process, root / "claude.log")) as spawn,
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        command = spawn.call_args.args[0]
        self.assertEqual(command[command.index("--model") + 1], "sonnet")
        self.assertEqual(command[command.index("--effort") + 1], "medium")

    def test_claude_worker_omits_model_flags_when_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            config = {
                "paths": {"status_file": str(root / "ai-status.json")},
                "providers": {
                    "claude": {
                        "allow_inbox_fallback": False,
                        "runtime": {
                            "cli": ".orchestrator/bin/claude",
                            "output_format": "stream-json",
                            "include_hook_events": True,
                        },
                    }
                },
            }
            request = DeliveryRequest(agent_id="claude", provider="claude", delivery_mode="claude_cli", message="wake")
            adapter = ClaudeCLIAdapter(config=config, provider_capabilities={"providers": {"claude": {"supports_auto_approve": True}}})
            fake_process = mock.Mock(pid=1234)

            with (
                mock.patch("adapters.claude_cli.configured_provider_binary", return_value=".orchestrator/bin/claude"),
                mock.patch("adapters.claude_cli.claude_auth_ready", return_value=True),
                mock.patch("adapters.base.spawn_background_process", return_value=(fake_process, root / "claude.log")) as spawn,
            ):
                result = adapter.deliver(request)

        self.assertTrue(result.ok)
        command = spawn.call_args.args[0]
        self.assertNotIn("--model", command)
        self.assertNotIn("--effort", command)

    def _claude_command(self, root: Path, **runtime: object) -> list[str]:
        """The argv a Claude worker is started with; MCP paths belong to `root`."""
        config = {
            "paths": {
                "status_file": str(root / "ai-status.json"),
                "claude_mcp_config": ".orchestrator/claude-approval-broker.mcp.json",
            },
            "providers": {
                "claude": {"allow_inbox_fallback": False, "runtime": {"cli": ".orchestrator/bin/claude", **runtime}}
            },
        }
        request = DeliveryRequest(agent_id="claude", provider="claude", delivery_mode="claude_cli", message="wake")
        adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
        with (
            mock.patch("adapters.claude_cli.configured_provider_binary", return_value="/opt/claude"),
            mock.patch("adapters.claude_cli.claude_auth_ready", return_value=True),
            mock.patch(
                "adapters.base.spawn_background_process", return_value=(mock.Mock(pid=1234), root / "claude.log")
            ) as spawn,
        ):
            self.assertTrue(adapter.deliver(request).ok)
        return spawn.call_args.args[0]

    def test_claude_worker_command_is_unchanged_without_a_permission_prompt_tool(self) -> None:
        mcp_path = common.ROOT / ".orchestrator" / "claude-approval-broker.mcp.json"
        expected = [
            "/opt/claude", "-p", "wake", "--output-format", "stream-json", "--verbose",
            "--include-hook-events", "--permission-mode", "acceptEdits",
        ]  # fmt: skip
        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertEqual(self._claude_command(Path(tmpdir)), expected)
            for unset in ({}, {"permission_prompt_tool": ""}):
                with self.subTest(unset=unset):
                    command = self._claude_command(Path(tmpdir), mcp_config="set", **unset)
                    self.assertEqual(command, [*expected, "--mcp-config", str(mcp_path)])

    def test_claude_worker_gets_the_permission_prompt_tool_and_a_broker_its_cwd_cannot_hide(self) -> None:
        """The CLI exits 1 at the first prompt when the named tool did not start.

        It resolves the broker script against the worker's cwd, which is another
        repository, or a branch holding an older broker, for many workers.
        """
        tool = "mcp__orchestrator_approval_broker__approval_prompt"
        with tempfile.TemporaryDirectory() as tmpdir:
            command = self._claude_command(Path(tmpdir), mcp_config="set", permission_prompt_tool=tool)
            self.assertEqual(command.count("--permission-prompt-tool"), 1)
            self.assertEqual(command[command.index("--permission-prompt-tool") + 1], tool)
            server = json.loads(command[command.index("--mcp-config") + 1])["mcpServers"]["orchestrator_approval_broker"]
            # Longer than the broker waits, in the milliseconds the CLI reads.
            self.assertGreater(server["timeout"], 3600 * 1000)
            # Start exactly what the CLI would start, from an unrelated directory.
            status_root = Path(tmpdir) / "board"
            (status_root / ".orchestrator").mkdir(parents=True)
            (status_root / ".orchestrator" / "config.json").write_text(json.dumps({"providers": {}}), encoding="utf-8")
            started = subprocess.run(
                [server["command"], *server["args"]],
                cwd=tmpdir,
                env={"PATH": os.environ.get("PATH", ""), **server["env"], common.STATUS_ROOT_ENV_VAR: str(status_root)},
                input='{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}\n',
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertEqual(started.returncode, 0, started.stderr)
        (tool_entry,) = json.loads(started.stdout)["result"]["tools"]
        self.assertEqual(f"mcp__orchestrator_approval_broker__{tool_entry['name']}", tool)



class ClaudeAuthProbeRefreshTests(unittest.TestCase):
    """The dispatch probe must not log Claude out when only the access token lapsed."""

    def _write_credentials(self, home: Path, **oauth: object) -> Path:
        credentials_path = home / ".claude" / ".credentials.json"
        credentials_path.parent.mkdir(parents=True)
        credentials_path.write_text(json.dumps({"claudeAiOauth": oauth}), encoding="utf-8")
        return credentials_path

    def _probe(self, home: Path) -> tuple[object, dict, mock.Mock, mock.Mock]:
        config = {
            "paths": {"claude_mcp_config": ".orchestrator/claude-approval-broker.mcp.json"},
            "providers": {
                "claude": {
                    "allow_inbox_fallback": False,
                    "runtime": {"cli": "claude", "home": str(home)},
                }
            }
        }
        status = mock.Mock(returncode=0, stdout=json.dumps({"loggedIn": True}))
        with (
            mock.patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "", "CLAUDE_CONFIG_DIR": ""}, clear=False),
            mock.patch("adapters.claude_cli.configured_provider_binary", return_value="/usr/bin/claude"),
            mock.patch.object(provider_permissions, "configured_provider_binary", return_value="/usr/bin/claude"),
            mock.patch.object(
                provider_permissions,
                "cli_probe",
                return_value={"ok": True, "verdict": "ran", "returncode": 0, "error": None},
            ),
            mock.patch.object(common, "run_command", return_value=status),
            mock.patch("urllib.request.urlopen") as urlopen,
            mock.patch.object(common, "write_json") as write_json,
        ):
            capability = ClaudeCLIAdapter(config=config, provider_capabilities={}).capability("claude")
            report = provider_permissions._claude_provider_report(
                config,
                provider_id="claude",
                claude_path=None,
                claude_version=None,
                claude_local={},
                claude_permissions={},
                workspace_settings={},
                claude_applied=False,
            )
        return capability, report, urlopen, write_json

    def test_expired_access_token_with_valid_refresh_token_is_dispatchable_offline(self) -> None:
        now_ms = int(common.time.time() * 1000)
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            credentials_path = self._write_credentials(
                home,
                accessToken="sk-ant-oat01-old",
                refreshToken="old-refresh",
                expiresAt=now_ms - 60_000,
                refreshTokenExpiresAt=now_ms + 86_400_000,
            )
            before = credentials_path.read_bytes()

            capability, report, urlopen, write_json = self._probe(home)

            self.assertTrue(capability.can_auto_deliver)
            self.assertEqual(capability.verified, "verified")
            self.assertTrue(report["auth_ready"])
            self.assertTrue(report["supports_auto_approve"])
            urlopen.assert_not_called()
            write_json.assert_not_called()
            self.assertEqual(credentials_path.read_bytes(), before)

    def test_expired_or_missing_refresh_token_is_not_authenticated(self) -> None:
        now_ms = int(common.time.time() * 1000)
        for refresh_fields in (
            {},
            {"refreshToken": "old-refresh", "refreshTokenExpiresAt": now_ms - 60_000},
        ):
            with self.subTest(refresh_fields=refresh_fields), tempfile.TemporaryDirectory() as tmpdir:
                home = Path(tmpdir)
                self._write_credentials(
                    home,
                    accessToken="sk-ant-oat01-old",
                    expiresAt=now_ms - 60_000,
                    **refresh_fields,
                )

                capability, report, urlopen, write_json = self._probe(home)

                self.assertFalse(capability.can_auto_deliver)
                self.assertEqual(
                    capability.notes,
                    "Claude CLI is installed but not authenticated; inbox fallback is disabled for this provider.",
                )
                self.assertFalse(report["auth_ready"])
                self.assertFalse(report["supports_auto_approve"])
                urlopen.assert_not_called()
                write_json.assert_not_called()

    def test_logged_in_status_without_stored_credentials_is_not_authenticated(self) -> None:
        for credentials in (None, {"mcpOAuth": {}}):
            with self.subTest(credentials=credentials), tempfile.TemporaryDirectory() as tmpdir:
                home = Path(tmpdir)
                credentials_path = home / ".claude" / ".credentials.json"
                if credentials is not None:
                    credentials_path.parent.mkdir(parents=True)
                    credentials_path.write_text(json.dumps(credentials), encoding="utf-8")

                capability, report, urlopen, write_json = self._probe(home)

                self.assertFalse(capability.can_auto_deliver)
                self.assertEqual(
                    capability.notes,
                    "Claude CLI is installed but not authenticated; inbox fallback is disabled for this provider.",
                )
                self.assertFalse(report["auth_ready"])
                self.assertFalse(report["supports_auto_approve"])
                urlopen.assert_not_called()
                write_json.assert_not_called()
                if credentials is None:
                    self.assertFalse(credentials_path.exists())



# Isolated stand-in for the official Claude CLI. It only ever touches the
# profile it is launched with (CLAUDE_CONFIG_DIR, else HOME/.claude), never
# prints a credential, and plays the CLI's own login lifecycle: `-p` renews a
# lapsed access token from the stored refresh token itself, the way the real
# CLI does on its next run, unless an env token overrides the stored login.
FAKE_CLAUDE_CLI = """#!{python}
import json, os, pathlib, sys, time
cfg = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.environ["HOME"], ".claude"))
cfg.mkdir(parents=True, exist_ok=True)
argv = sys.argv[1:]
mode_file = cfg / "mode"
mode = mode_file.read_text().strip() if mode_file.exists() else "renew"
with (cfg / "cli-calls.jsonl").open("a") as fh:
    fh.write(json.dumps({{"argv": argv[:2], "env_token": bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"))}}) + "\\n")
creds_path = cfg / ".credentials.json"
if argv[:2] == ["auth", "status"]:
    if mode == "hang":
        time.sleep(30)
    print(json.dumps({{"loggedIn": mode != "logged_out" and creds_path.exists()}}))
    sys.exit(0)
if mode == "revoked":
    print('Failed to authenticate. API Error: 401 {{"type":"error","error":{{"type":"authentication_error","message":"OAuth token has been revoked"}}}}')
    sys.exit(1)
if mode == "quota":
    print("You've hit your limit - resets later")
    sys.exit(1)
if not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
    data = json.loads(creds_path.read_text())
    oauth = data["claudeAiOauth"]
    if oauth.get("expiresAt", 0) <= time.time() * 1000:
        oauth["accessToken"] = "sk-ant-oat01-renewed-by-cli"
        oauth["expiresAt"] = int(time.time() * 1000) + 3_600_000
        creds_path.write_text(json.dumps(data))
print(json.dumps({{"type": "result", "subtype": "success", "result": "work done"}}))
"""


class ClaudeNativeLoginDeliveryTests(unittest.TestCase):
    """Delivery leaves login renewal to each slot's own CLI and starts it once."""

    SECRETS = ("sk-ant-oat01-old", "sk-ant-oat01-fresh", "old-refresh", "fresh-refresh", "sk-ant-oat01-renewed-by-cli")

    def setUp(self) -> None:
        isolate_claude_profile(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cli = self.root / "bin" / "claude"
        self.cli.parent.mkdir()
        self.cli.write_text(FAKE_CLAUDE_CLI.format(python=sys.executable), encoding="utf-8")
        self.cli.chmod(0o755)
        self.now_ms = int(common.time.time() * 1000)
        self.runs: list[dict] = []
        # The orchestrator must never call the token endpoint itself.
        urlopen = mock.patch("urllib.request.urlopen", side_effect=AssertionError("network used"))
        urlopen.start()
        self.addCleanup(urlopen.stop)

    def _slot(self, name: str, *, mode: str = "renew", **oauth: object) -> Path:
        config_dir = self.root / f"{name}-config"
        config_dir.mkdir()
        (config_dir / "mode").write_text(mode, encoding="utf-8")
        if oauth:
            (config_dir / ".credentials.json").write_text(json.dumps({"claudeAiOauth": oauth}), encoding="utf-8")
        return config_dir

    def _config(
        self,
        slots: dict[str, Path],
        *,
        inbox_fallback: bool = False,
        runtime_extra: dict[str, dict] | None = None,
    ) -> dict:
        config = {
            "paths": {"status_file": str(self.root / "ai-status.json")},
            "providers": {
                name: {
                    "allow_inbox_fallback": inbox_fallback,
                    "runtime": {
                        "cli": str(self.cli),
                        "env": {"CLAUDE_CONFIG_DIR": str(config_dir)},
                        "output_format": "stream-json",
                        "include_hook_events": True,
                    },
                }
                for name, config_dir in slots.items()
            },
        }
        for name, extra in (runtime_extra or {}).items():
            runtime = config["providers"][name]["runtime"]
            runtime["env"].update(extra.pop("env", {}))
            runtime.update(extra)
        return config

    def _cli_calls(self, config_dir: Path) -> list[dict]:
        path = config_dir / "cli-calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def _work_runs(self, config_dir: Path) -> int:
        return sum(1 for call in self._cli_calls(config_dir) if call["argv"][:1] == ["-p"])

    def _fake_spawn(self, command, *, cwd, log_path, env, **_kwargs):
        """Run the stand-in CLI to completion so its work report is observable."""
        config_dir = Path(env.get("CLAUDE_CONFIG_DIR") or Path(env["HOME"]) / ".claude")
        credentials = config_dir / ".credentials.json"
        before = credentials.read_bytes() if credentials.exists() else None
        completed = subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)
        self.runs.append(
            {
                "config_dir": config_dir,
                "credentials_before_cli": before,
                "env": dict(env),
                "returncode": completed.returncode,
                "output": completed.stdout + completed.stderr,
            }
        )
        return mock.Mock(pid=4242 + len(self.runs)), Path(log_path)

    def _deliver(self, config: dict, slot: str, *, os_env: dict | None = None):
        adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
        request = DeliveryRequest(agent_id=slot, provider=slot, delivery_mode="claude_cli", message="do the task")
        with (
            mock.patch.dict(os.environ, os_env or {}, clear=False),
            mock.patch("adapters.base.spawn_background_process", side_effect=self._fake_spawn) as spawn,
        ):
            capability = adapter.capability(slot)
            result = adapter.deliver(request)
        return capability, result, spawn

    def _assert_no_secret(self, result) -> None:
        blob = json.dumps(
            {
                "notes": result.notes,
                "error": result.error,
                "command": result.command,
                "metadata": result.metadata,
            },
            default=str,
        )
        for secret in self.SECRETS:
            self.assertNotIn(secret, blob)

    def test_two_idle_slots_each_run_once_and_cli_renews_its_own_login(self) -> None:
        idle = self._slot(
            "claude",
            accessToken="sk-ant-oat01-old",
            refreshToken="old-refresh",
            expiresAt=self.now_ms - 6 * 3_600_000,
            refreshTokenExpiresAt=self.now_ms + 86_400_000,
        )
        fresh = self._slot(
            "claude2",
            accessToken="sk-ant-oat01-fresh",
            refreshToken="fresh-refresh",
            expiresAt=self.now_ms + 3_600_000,
        )
        idle_before = (idle / ".credentials.json").read_bytes()
        fresh_before = (fresh / ".credentials.json").read_bytes()
        config = self._config({"claude": idle, "claude2": fresh})
        # A stale mirror of the idle slot's access token in the supervisor env
        # must not reach either worker: it would override the CLI's own login.
        stale_mirror = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-old"}

        for slot, config_dir, before in (("claude", idle, idle_before), ("claude2", fresh, fresh_before)):
            with self.subTest(slot=slot):
                self.runs.clear()
                capability, result, spawn = self._deliver(config, slot, os_env=stale_mirror)

                self.assertTrue(capability.can_auto_deliver)
                self.assertEqual(capability.delivery_mode, "claude_cli")
                self.assertTrue(result.ok)
                self.assertTrue(result.auto_delivered)
                self.assertEqual(result.mode, "claude_cli")
                spawn.assert_called_once()
                self.assertEqual(self._work_runs(config_dir), 1)
                run = self.runs[0]
                self.assertEqual(run["config_dir"], config_dir)
                self.assertEqual(run["returncode"], 0)
                self.assertIn('"result": "work done"', run["output"])
                self.assertFalse("CLAUDE_CODE_OAUTH_TOKEN" in run["env"], "worker env carries an OAuth token")
                # Probe and delivery left the credentials alone; only the CLI renewed them.
                self.assertEqual(run["credentials_before_cli"], before)
                self._assert_no_secret(result)
                self.assertFalse(any(call["env_token"] for call in self._cli_calls(config_dir)))

        renewed = json.loads((idle / ".credentials.json").read_text(encoding="utf-8"))["claudeAiOauth"]
        self.assertEqual(renewed["accessToken"], "sk-ant-oat01-renewed-by-cli")
        # The fresh slot is neither renewed nor touched by the other slot's run.
        self.assertEqual((fresh / ".credentials.json").read_bytes(), fresh_before)

    def _expire(self, config_dir: Path) -> None:
        path = config_dir / ".credentials.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["claudeAiOauth"]["expiresAt"] = self.now_ms - 3_600_000
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_two_lapsed_slots_never_receive_another_slots_token_even_after_renewal(self) -> None:
        slots = {
            "claude": self._slot(
                "claude",
                accessToken="sk-ant-oat01-old",
                refreshToken="old-refresh",
                expiresAt=self.now_ms - 6 * 3_600_000,
            ),
            "claude2": self._slot(
                "claude2",
                accessToken="sk-ant-oat01-fresh",
                refreshToken="fresh-refresh",
                expiresAt=self.now_ms - 2 * 3_600_000,
            ),
        }
        config = self._config(slots)
        # The supervisor env still carries the first slot's old access token,
        # and later the token its CLI renewed: neither is the second slot's.
        for idle_round, parent_token in enumerate(("sk-ant-oat01-old", "sk-ant-oat01-renewed-by-cli")):
            if idle_round:
                # Renewed logins sit idle again until the access tokens lapse.
                for config_dir in slots.values():
                    self._expire(config_dir)
            for slot, config_dir in slots.items():
                with self.subTest(round=idle_round, slot=slot):
                    self.runs.clear()
                    before = (config_dir / ".credentials.json").read_bytes()
                    capability, result, spawn = self._deliver(
                        config, slot, os_env={"CLAUDE_CODE_OAUTH_TOKEN": parent_token}
                    )

                    self.assertTrue(capability.can_auto_deliver)
                    self.assertTrue(result.ok)
                    self.assertTrue(result.auto_delivered)
                    spawn.assert_called_once()
                    self.assertEqual(self._work_runs(config_dir), idle_round + 1)
                    run = self.runs[0]
                    self.assertEqual(run["config_dir"], config_dir)
                    self.assertEqual(run["returncode"], 0)
                    self.assertIn('"result": "work done"', run["output"])
                    self.assertFalse("CLAUDE_CODE_OAUTH_TOKEN" in run["env"], "worker env carries an OAuth token")
                    self.assertEqual(run["credentials_before_cli"], before)
                    self.assertFalse(any(call["env_token"] for call in self._cli_calls(config_dir)))
                    self._assert_no_secret(result)
                    renewed = json.loads((config_dir / ".credentials.json").read_text(encoding="utf-8"))
                    self.assertEqual(renewed["claudeAiOauth"]["accessToken"], "sk-ant-oat01-renewed-by-cli")
                    self.assertGreater(renewed["claudeAiOauth"]["expiresAt"], self.now_ms)

        second = json.loads((slots["claude2"] / ".credentials.json").read_text(encoding="utf-8"))["claudeAiOauth"]
        self.assertEqual(second["refreshToken"], "fresh-refresh")

    def test_slot_on_supervisor_profile_outlives_its_own_stale_env_token(self) -> None:
        config_dir = self._slot(
            "claude",
            accessToken="sk-ant-oat01-old",
            refreshToken="old-refresh",
            expiresAt=self.now_ms - 3_600_000,
        )
        config = self._config({"claude": config_dir})
        # The supervisor runs on this very profile and keeps the access token it
        # was started with. Once the CLI has renewed the login, that token no
        # longer matches the stored one, yet it is still not a long-lived login.
        parent = {"CLAUDE_CONFIG_DIR": str(config_dir), "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-old"}
        for idle_round in range(2):
            with self.subTest(round=idle_round):
                self.runs.clear()
                self._expire(config_dir)
                capability, result, spawn = self._deliver(config, "claude", os_env=parent)

                self.assertTrue(capability.can_auto_deliver)
                self.assertTrue(result.ok)
                spawn.assert_called_once()
                self.assertEqual(self._work_runs(config_dir), idle_round + 1)
                self.assertIn('"result": "work done"', self.runs[0]["output"])
                self.assertFalse("CLAUDE_CODE_OAUTH_TOKEN" in self.runs[0]["env"], "worker env carries an OAuth token")
                self.assertFalse(any(call["env_token"] for call in self._cli_calls(config_dir)))
                self._assert_no_secret(result)

    def _copy_sources(self) -> tuple[tuple[str, dict], ...]:
        """The same copy of a stored access token, configured either way."""
        token_file = self.root / "copied-token"
        token_file.write_text("sk-ant-oat01-old\n", encoding="utf-8")
        return (
            ("runtime_env", {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-old"}}),
            ("token_file", {"oauth_token_file": str(token_file)}),
        )

    def _restart_supervisor(self) -> None:
        """Forget what only this process remembers."""
        common._CLAUDE_LOGIN_COPIES_SEEN.clear()

    def _stored_login(self, config_dir: Path) -> dict:
        return json.loads((config_dir / ".credentials.json").read_text(encoding="utf-8"))["claudeAiOauth"]

    def _assert_runs_once_on_stored_login(self, config: dict, config_dir: Path, *, total_runs: int) -> None:
        self.runs.clear()
        capability, result, spawn = self._deliver(config, "claude")
        self.assertTrue(capability.can_auto_deliver)
        self.assertTrue(result.ok)
        self.assertTrue(result.auto_delivered)
        spawn.assert_called_once()
        self.assertEqual(self._work_runs(config_dir), total_runs)
        self.assertEqual(self.runs[0]["returncode"], 0)
        self.assertFalse("CLAUDE_CODE_OAUTH_TOKEN" in self.runs[0]["env"], "worker env carries the stale copy")
        self.assertFalse(any(call["env_token"] for call in self._cli_calls(config_dir)))
        self._assert_no_secret(result)
        # The stand-in reports success even on a stale login, so check the login.
        stored = self._stored_login(config_dir)
        self.assertEqual(stored["accessToken"], "sk-ant-oat01-renewed-by-cli")
        self.assertGreater(stored["expiresAt"], self.now_ms)

    def test_configured_copy_of_the_login_stays_dropped_after_the_cli_renewed_it(self) -> None:
        for restart in (False, True):
            for source, extra in self._copy_sources():
                with self.subTest(configured_in=source, supervisor_restarts=restart):
                    config_dir = self._slot(f"{source}-{restart}", **self._lapsed("old"))
                    config = self._config({"claude": config_dir}, runtime_extra={"claude": extra})
                    configured = json.dumps(config, sort_keys=True)
                    # Lapsed, then still fresh after the renewal, then idle again.
                    for total_runs, idle in enumerate((False, False, True), start=1):
                        if idle:
                            self._expire(config_dir)
                        if restart:
                            self._restart_supervisor()
                        self._assert_runs_once_on_stored_login(config, config_dir, total_runs=total_runs)
                    self.assertEqual(json.dumps(config, sort_keys=True), configured)
        self.assertEqual((self.root / "copied-token").read_text(encoding="utf-8"), "sk-ant-oat01-old\n")
        # What is remembered is neither a credential nor derived reversibly from one.
        markers = list((self.root / ".orchestrator" / "worker-runtime" / "claude-login-copies").iterdir())
        self.assertEqual(len(markers), 4)
        for marker in markers:
            self.assertRegex(marker.name, r"^[0-9a-f]{64}$")
            self.assertEqual(marker.read_bytes(), b"")

    def test_copy_seen_by_a_read_only_probe_stays_dropped_after_an_outside_renewal(self) -> None:
        for source, extra in self._copy_sources():
            with self.subTest(configured_in=source):
                config_dir = self._slot(source, **self._lapsed("old"))
                config = self._config({"claude": config_dir}, runtime_extra={"claude": extra})
                files = sorted(self.root.rglob("*"))
                before = (config_dir / ".credentials.json").read_bytes()
                adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
                with mock.patch.object(common, "run_command", return_value=mock.Mock(
                    returncode=0, stdout=json.dumps({"loggedIn": True})
                )):
                    self.assertTrue(adapter.capability("claude").can_auto_deliver)
                self.assertEqual(sorted(self.root.rglob("*")), files)
                self.assertEqual((config_dir / ".credentials.json").read_bytes(), before)

                # Someone runs the CLI on this profile before the next dispatch.
                renewed = {**self._lapsed("renewed-by-cli"), "expiresAt": self.now_ms + 3_600_000}
                (config_dir / ".credentials.json").write_text(
                    json.dumps({"claudeAiOauth": renewed}), encoding="utf-8"
                )
                self._assert_runs_once_on_stored_login(config, config_dir, total_runs=1)

    def test_remembered_copy_does_not_outlaw_another_token_or_another_profile(self) -> None:
        config_dir = self._slot("claude", **self._lapsed("old"))
        other_dir = self._slot("claude2", **self._lapsed("fresh"))
        copy = {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-old"}}
        config = self._config({"claude": config_dir}, runtime_extra={"claude": copy})
        self._assert_runs_once_on_stored_login(config, config_dir, total_runs=1)

        # The operator replaces the copy with an independent long-lived token;
        # the other slot's own configuration is judged on its own profile.
        for slot, profile, token in (
            ("claude", config_dir, "sk-ant-oat01-configured"),
            ("claude2", other_dir, "sk-ant-oat01-old"),
        ):
            with self.subTest(slot=slot):
                extra = {"env": {"CLAUDE_CODE_OAUTH_TOKEN": token}}
                for _ in range(2):
                    self._restart_supervisor()
                    self.runs.clear()
                    own = self._config({slot: profile}, runtime_extra={slot: {"env": dict(extra["env"])}})
                    capability, result, spawn = self._deliver(own, slot)
                    self.assertTrue(capability.can_auto_deliver)
                    self.assertTrue(result.ok)
                    spawn.assert_called_once()
                    self.assertTrue(
                        self.runs[0]["env"].get("CLAUDE_CODE_OAUTH_TOKEN") == token,
                        "worker did not receive the slot's configured token",
                    )

    def test_slot_configured_long_lived_token_stays_over_parent_leftover(self) -> None:
        token_file = self.root / "claude2-token"
        token_file.write_text("sk-ant-oat01-slot2-file\n", encoding="utf-8")
        slots = {
            name: self._slot(
                name,
                accessToken="sk-ant-oat01-old",
                refreshToken="old-refresh",
                expiresAt=self.now_ms - 3_600_000,
            )
            for name in ("claude", "claude2")
        }
        config = self._config(
            slots,
            runtime_extra={
                "claude": {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-slot1-env"}},
                "claude2": {"oauth_token_file": str(token_file)},
            },
        )
        expected = {"claude": "sk-ant-oat01-slot1-env", "claude2": "sk-ant-oat01-slot2-file"}
        for slot, config_dir in slots.items():
            with self.subTest(slot=slot):
                self.runs.clear()
                capability, result, spawn = self._deliver(
                    config, slot, os_env={"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-parent"}
                )

                self.assertTrue(capability.can_auto_deliver)
                self.assertTrue(result.ok)
                spawn.assert_called_once()
                self.assertEqual(self._work_runs(config_dir), 1)
                self.assertEqual(self.runs[0]["env"]["CLAUDE_CODE_OAUTH_TOKEN"], expected[slot])
                self.assertTrue(all(call["env_token"] for call in self._cli_calls(config_dir)))
                blob = json.dumps(
                    {"notes": result.notes, "error": result.error, "command": result.command,
                     "metadata": result.metadata},
                    default=str,
                )
                self.assertNotIn(expected[slot], blob)
                self.assertNotIn("sk-ant-oat01-parent", blob)

    def _home_slot(self, name: str, **oauth: object) -> tuple[Path, Path]:
        """A slot configured through `runtime.home` alone, as (home, profile)."""
        home = self.root / f"{name}-home"
        profile = home / ".claude"
        profile.mkdir(parents=True)
        if oauth:
            (profile / ".credentials.json").write_text(json.dumps({"claudeAiOauth": oauth}), encoding="utf-8")
        return home, profile

    def _home_config(self, homes: dict[str, Path]) -> dict:
        config = self._config(homes)
        for name, home in homes.items():
            runtime = config["providers"][name]["runtime"]
            runtime["env"].pop("CLAUDE_CONFIG_DIR")
            runtime["home"] = str(home)
        return config

    def _lapsed(self, label: str) -> dict[str, object]:
        return {
            "accessToken": f"sk-ant-oat01-{label}",
            "refreshToken": f"{label}-refresh",
            "expiresAt": self.now_ms - 3_600_000,
        }

    def test_logged_out_home_slot_never_runs_on_the_supervisors_profile(self) -> None:
        parent_profile = self._slot("parent", **self._lapsed("old"))
        before = (parent_profile / ".credentials.json").read_bytes()
        home, profile = self._home_slot("claude2")
        capability, result, spawn = self._deliver(
            self._home_config({"claude2": home}),
            "claude2",
            os_env={"CLAUDE_CONFIG_DIR": str(parent_profile), "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-old"},
        )

        self.assertFalse(capability.can_auto_deliver)
        self.assertFalse(result.ok)
        self.assertFalse(result.auto_delivered)
        self.assertIn("not authenticated", result.error or "")
        spawn.assert_not_called()
        # Not even the offline probe looked at the supervisor's profile.
        self.assertEqual(self._cli_calls(parent_profile), [])
        self.assertEqual(self._work_runs(profile), 0)
        self.assertEqual((parent_profile / ".credentials.json").read_bytes(), before)
        self._assert_no_secret(result)

    def test_two_renewable_home_slots_each_run_once_on_their_own_profile(self) -> None:
        parent_profile = self._slot("parent", **self._lapsed("parent"))
        parent_before = (parent_profile / ".credentials.json").read_bytes()
        homes, profiles = {}, {}
        for name, label in (("claude", "old"), ("claude2", "fresh")):
            homes[name], profiles[name] = self._home_slot(name, **self._lapsed(label))
        config = self._home_config(homes)
        parent = {"CLAUDE_CONFIG_DIR": str(parent_profile), "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-parent"}
        for slot, other in (("claude", "claude2"), ("claude2", "claude")):
            with self.subTest(slot=slot):
                self.runs.clear()
                other_before = (profiles[other] / ".credentials.json").read_bytes()
                capability, result, spawn = self._deliver(config, slot, os_env=parent)

                self.assertTrue(capability.can_auto_deliver)
                self.assertTrue(result.ok)
                spawn.assert_called_once()
                run = self.runs[0]
                self.assertEqual(run["env"]["HOME"], str(homes[slot]))
                self.assertFalse("CLAUDE_CONFIG_DIR" in run["env"], "worker env carries the supervisor's profile")
                self.assertFalse("CLAUDE_CODE_OAUTH_TOKEN" in run["env"], "worker env carries an OAuth token")
                self.assertIn('"result": "work done"', run["output"])
                self.assertEqual(self._work_runs(profiles[slot]), 1)
                self.assertEqual((profiles[other] / ".credentials.json").read_bytes(), other_before)
                renewed = json.loads((profiles[slot] / ".credentials.json").read_text(encoding="utf-8"))
                self.assertEqual(renewed["claudeAiOauth"]["accessToken"], "sk-ant-oat01-renewed-by-cli")
                self._assert_no_secret(result)
        self.assertEqual(self._cli_calls(parent_profile), [])
        self.assertEqual((parent_profile / ".credentials.json").read_bytes(), parent_before)

    def test_config_dir_the_slot_sets_itself_stays_next_to_its_home(self) -> None:
        parent_profile = self._slot("parent", **self._lapsed("parent"))
        own_profile = self._slot("claude2", **self._lapsed("old"))
        home, home_profile = self._home_slot("claude2")
        config = self._config({"claude2": own_profile}, runtime_extra={"claude2": {"home": str(home)}})
        capability, result, spawn = self._deliver(
            config, "claude2", os_env={"CLAUDE_CONFIG_DIR": str(parent_profile)}
        )

        self.assertTrue(capability.can_auto_deliver)
        self.assertTrue(result.ok)
        spawn.assert_called_once()
        self.assertEqual(self.runs[0]["env"]["CLAUDE_CONFIG_DIR"], str(own_profile))
        self.assertEqual(self.runs[0]["env"]["HOME"], str(home))
        self.assertEqual(self._work_runs(own_profile), 1)
        self.assertEqual(self._cli_calls(home_profile) + self._cli_calls(parent_profile), [])

    def test_slot_without_profile_settings_keeps_the_supervisors_profile(self) -> None:
        parent_profile = self._slot("parent", **self._lapsed("old"))
        config = self._config({"claude": parent_profile})
        config["providers"]["claude"]["runtime"]["env"] = {}
        capability, result, spawn = self._deliver(
            config, "claude", os_env={"CLAUDE_CONFIG_DIR": str(parent_profile)}
        )

        self.assertTrue(capability.can_auto_deliver)
        self.assertTrue(result.ok)
        spawn.assert_called_once()
        self.assertEqual(self._work_runs(parent_profile), 1)

    def test_configured_long_lived_token_wins_over_a_fresh_stored_login(self) -> None:
        token_file = self.root / "slot-token"
        token_file.write_text("sk-ant-oat01-configured\n", encoding="utf-8")
        for name, extra in (
            ("runtime_env", {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-configured"}}),
            ("token_file", {"oauth_token_file": str(token_file)}),
        ):
            with self.subTest(configured_in=name):
                self.runs.clear()
                config_dir = self._slot(
                    name,
                    accessToken="sk-ant-oat01-fresh",
                    refreshToken="fresh-refresh",
                    expiresAt=self.now_ms + 3_600_000,
                )
                before = (config_dir / ".credentials.json").read_bytes()
                capability, result, spawn = self._deliver(
                    self._config({"claude": config_dir}, runtime_extra={"claude": extra}),
                    "claude",
                    os_env={"CLAUDE_CONFIG_DIR": str(config_dir), "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-parent"},
                )

                self.assertTrue(capability.can_auto_deliver)
                self.assertTrue(result.ok)
                spawn.assert_called_once()
                self.assertEqual(self._work_runs(config_dir), 1)
                self.assertTrue(
                    self.runs[0]["env"].get("CLAUDE_CODE_OAUTH_TOKEN") == "sk-ant-oat01-configured",
                    "worker did not receive the slot's configured token",
                )
                self.assertEqual((config_dir / ".credentials.json").read_bytes(), before)
                self.assertNotIn("sk-ant-oat01-configured", repr(result))
                self._assert_no_secret(result)

    def _copy_record(self, status_root: Path) -> Path:
        return status_root / ".orchestrator" / "worker-runtime" / "claude-login-copies"

    def _copy_case(self, status_root: Path, *, renewed: bool) -> tuple[dict, Path]:
        """A slot whose configured token copies its lapsed stored login.

        With `renewed`, one delivery has already run: it recorded the copy and
        the CLI renewed the login, so only that record still tells the
        configured token is a stale copy. The supervisor then restarts.
        """
        config_dir = self._slot(f"{status_root.name}-profile", **self._lapsed("old"))
        config = self._config(
            {"claude": config_dir}, runtime_extra={"claude": {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-old"}}}
        )
        config["paths"] = {
            "status_file": str(status_root / "ai-status.json"),
            "state_file": str(status_root / ".orchestrator" / "state.json"),
            "activity_log": str(status_root / "activity.jsonl"),
        }
        config["agents"] = {"claude": {"provider": "claude", "adapter": "claude_cli"}}
        self._restart_supervisor()
        if renewed:
            _, result, _ = self._deliver(config, "claude")
            self.assertTrue(result.ok)
            self.assertEqual(self._stored_login(config_dir)["accessToken"], "sk-ant-oat01-renewed-by-cli")
            self.assertEqual(len(list(self._copy_record(status_root).iterdir())), 1)
            self._restart_supervisor()
        return config, config_dir

    def _break_copy_record(self, status_root: Path, fault: str) -> Path | None:
        """Make one step of the login-copy record raise PermissionError; returns what to restore."""
        record = self._copy_record(status_root)
        if fault == "none":
            return None
        if fault == "mkdir":
            record.parent.mkdir(parents=True, exist_ok=True)
            record.parent.chmod(0o500)
            return record.parent
        record.mkdir(parents=True, exist_ok=True)
        # "lookup": a marker cannot even be checked; "write": none can be created.
        record.chmod(0o000 if fault == "lookup" else 0o500)
        return record

    def _activity(self, config: dict) -> list[dict]:
        path = Path(config["paths"]["activity_log"])
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    # (fault, renewed): which record step fails, and whether the login was renewed since the copy was recorded.
    RECORD_FAULTS = (("none", False), ("lookup", False), ("mkdir", False), ("write", False), ("lookup", True))

    def test_unusable_copy_record_starts_nothing_and_reaches_the_unavailable_flow(self) -> None:
        """A login-copy record that cannot be read or written never ends dispatch in an exception."""
        import supervisor

        for fault, renewed in self.RECORD_FAULTS:
            for case in ("renewable", "logged_out", "cli_missing"):
                with (
                    self.subTest(fault=fault, renewed=renewed, case=case),
                    tempfile.TemporaryDirectory(dir=self.root) as tmpdir,
                ):
                    status_root = Path(tmpdir)
                    config, config_dir = self._copy_case(status_root, renewed=renewed)
                    if case == "logged_out":
                        (config_dir / "mode").write_text("logged_out", encoding="utf-8")
                    if case == "cli_missing":
                        config["providers"]["claude"]["runtime"]["cli"] = str(self.root / "bin" / "absent")
                    before = (config_dir / ".credentials.json").read_bytes()
                    runs_before = self._work_runs(config_dir)
                    restore = self._break_copy_record(status_root, fault)
                    state: dict = {"workers": {}, "queue": {"events": {"wake": {"status": "queued"}}}}
                    request = DeliveryRequest(
                        agent_id="claude", provider="claude", delivery_mode="claude_cli", message="do the task"
                    )
                    self.runs.clear()
                    try:
                        capability = ClaudeCLIAdapter(config=config, provider_capabilities={}).capability("claude")
                        with mock.patch("adapters.base.spawn_background_process", side_effect=self._fake_spawn) as spawn:
                            ok, message, result = supervisor.start_worker_for_request(
                                config, state, {}, request, queue_event_id="wake", attempt_count=1, event_id_for_log="wake"
                            )
                        # The same fault seen directly at the adapter, for its stated reason.
                        with mock.patch("adapters.base.spawn_background_process", side_effect=self._fake_spawn) as again:
                            error = "" if ok else ClaudeCLIAdapter(config=config, provider_capabilities={}).deliver(request).error or ""
                    finally:
                        if restore is not None:
                            restore.chmod(0o755)

                    # The read-only probe cannot know that a launch will fail to record.
                    self.assertEqual(capability.can_auto_deliver, case == "renewable" and not renewed)
                    if case == "renewable" and fault == "none":
                        self.assertTrue(ok, message)
                        spawn.assert_called_once()
                        self.assertEqual(self._work_runs(config_dir), runs_before + 1)
                        self.assertIn('"result": "work done"', self.runs[0]["output"])
                        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", self.runs[0]["env"])
                        self.assertEqual(len(list(self._copy_record(status_root).iterdir())), 1)
                        continue
                    # Zero launches and an explicit failed dispatch through the
                    # existing worker_failed flow, not an escaped exception.
                    self.assertFalse(ok)
                    self.assertIsNone(result)
                    self.assertTrue(message)
                    self.assertNotIn("sk-ant-oat01-old", message)
                    spawn.assert_not_called()
                    self.assertEqual(self._work_runs(config_dir), runs_before)
                    self.assertEqual(state["workers"], {})
                    self.assertEqual((config_dir / ".credentials.json").read_bytes(), before)
                    self.assertEqual([entry["type"] for entry in self._activity(config)], ["worker_failed"])
                    self.assertEqual(again.call_count, 0)
                    if case == "cli_missing":
                        self.assertIn("Claude CLI is unavailable", error)
                    elif case == "renewable" or renewed:
                        # Not misreported as a missing login: the record is what failed,
                        # and it is refused whatever the inbox policy says.
                        self.assertIn("login-copy record could not be read or written", error)
                        self.assertNotIn("inbox fallback is disabled", error)
                    else:
                        self.assertIn("not authenticated", error)
                    if fault == "none":
                        # A slot that is not going to run records nothing.
                        self.assertFalse(self._copy_record(status_root).exists())

    def _queue_rounds(
        self,
        config: dict,
        events: list[dict],
        state: dict,
        rounds: int,
        *,
        cached_report: bool = False,
        pid_alive: bool | None = True,
    ) -> list[dict]:
        """Run the supervisor's queue cycle `rounds` times, each on a fresh capability probe.

        Only the board, the event source and workspace preparation are stood
        in; capability, delivery, failure handling and polling are the real ones.
        With `cached_report` each round instead runs the supervisor's own tick
        order on the report `load_provider_report()` returns, and with
        `pid_alive=None` worker liveness is the real check.
        """
        import runtime_state
        import supervisor

        status_root = Path(config["paths"]["status_file"]).parent
        reports = []

        def request_for(_config, event, agent_id_override=None):
            return DeliveryRequest(
                agent_id="claude",
                provider="claude",
                delivery_mode="claude_cli",
                message="do the task",
                task_id=event["task_id"],
                reason=event["reason"],
                metadata={"workspace_path": str(status_root)},
            )

        with (
            mock.patch.object(supervisor, "load_event_queue", return_value=events),
            (
                contextlib.nullcontext()
                if any(agent.get("worker_slots") for agent in config["agents"].values())
                else mock.patch.object(supervisor, "build_request", side_effect=request_for)
            ),
            mock.patch.object(supervisor, "prepare_worker_workspace", return_value=(True, None)),
            mock.patch.object(supervisor, "stale_dispatch_skip_message", return_value=None),
            mock.patch.object(supervisor, "queue_event_is_orphaned", return_value=False),
            mock.patch.object(supervisor, "sync_dispatched_task_status"),
            (
                contextlib.nullcontext()
                if pid_alive is None
                else mock.patch.object(supervisor, "pid_is_alive", return_value=pid_alive)
            ),
            mock.patch("adapters.base.spawn_background_process", side_effect=self._fake_spawn),
        ):
            for _ in range(rounds):
                if cached_report:
                    report = supervisor.load_provider_report(config)
                    reports.append(report["agent_adapters"][events[0]["target_agent"]])
                    supervisor.poll_workers(config, state, report)
                    supervisor.process_queue(config, state, report)
                else:
                    capability = ClaudeCLIAdapter(config=config, provider_capabilities={}).capability("claude")
                    report = {"agent_adapters": {"claude": capability.as_dict()}}
                    reports.append(report["agent_adapters"]["claude"])
                    supervisor.process_queue(config, state, report)
                    supervisor.poll_workers(config, state, report)
                runtime_state.save_runtime_state(config, state)
        return reports

    def _cache_ready_report(self, config: dict, status_root: Path) -> None:
        """Store this slot's ready capability as the report, and stop refreshing it."""
        capability = ClaudeCLIAdapter(config=config, provider_capabilities={}).capability("claude")
        self.assertTrue(capability.can_auto_deliver)
        path = status_root / ".orchestrator" / "provider-capabilities.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"agent_adapters": {"claude": capability.as_dict()}}), encoding="utf-8")
        config["paths"]["provider_capabilities"] = str(path)
        config["supervisor"] = {"auto_refresh_provider_capabilities": False}

    def _status_checks(self, config_dir: Path) -> int:
        return sum(1 for call in self._cli_calls(config_dir) if call["argv"] == ["auth", "status"])

    def _authorize_retry(self, config: dict, receipt: str) -> None:
        path = Path(config["paths"]["status_file"])
        status = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(status["tasks"][0]["id"], "Q-1")
        status["tasks"][0]["supervisor_retry"] = receipt
        path.write_text(json.dumps(status), encoding="utf-8")

    def _queue_case(self, status_root: Path, *, renewed: bool) -> tuple[dict, Path, list[dict], dict]:
        config, config_dir = self._copy_case(status_root, renewed=renewed)
        # The provider default: inbox fallback on (provider_runtime.inbox_fallback_enabled).
        config["providers"]["claude"].pop("allow_inbox_fallback")
        config["paths"]["approval_queue"] = str(status_root / ".orchestrator" / "approval-queue.json")
        (status_root / "ai-status.json").write_text(
            json.dumps({"tasks": [{"id": "Q-1", "owner": "claude", "status": "in_progress"}]}), encoding="utf-8"
        )
        events = [
            {"event_id": "wake-1", "target_agent": "claude", "provider": "claude", "task_id": "Q-1", "reason": "owned_in_progress_dispatch"}
        ]
        return config, config_dir, events, {"workers": {}, "queue": {"events": {}}}

    def test_unwritable_copy_record_fails_the_wake_once_then_delivers_once_after_repair(self) -> None:
        with tempfile.TemporaryDirectory(dir=self.root) as tmpdir:
            status_root = Path(tmpdir)
            config, config_dir, events, state = self._queue_case(status_root, renewed=False)
            restore = self._break_copy_record(status_root, "write")
            try:
                reports = self._queue_rounds(config, events, state, rounds=4)
            finally:
                restore.chmod(0o755)

            # The read-only probe cannot see an unwritable record, so the
            # launch is where it fails: once, explicitly, never into the inbox.
            self.assertTrue(all(report["can_auto_deliver"] for report in reports))
            record = state["queue"]["events"]["wake-1"]
            self.assertEqual(record["status"], "failed")
            self.assertEqual(record["attempt_count"], 1)
            self.assertIn("login-copy record could not be read or written", record["error"])
            self.assertEqual(state["workers"], {})
            self.assertEqual(self.runs, [])
            self.assertEqual(self._work_runs(config_dir), 0)
            self.assertFalse((status_root / ".llm-inbox").exists())
            activity = self._activity(config)
            self.assertEqual([entry["type"] for entry in activity], ["worker_failed"])
            self.assertNotIn("not authenticated", json.dumps(activity))
            self.assertNotIn("sk-ant-oat01-old", json.dumps(activity) + json.dumps(state))

            # Once the record can be written, the next wake-up runs the CLI once.
            self._authorize_retry(config, "wake-1")
            events.append(dict(events[0], event_id="wake-2"))
            self._queue_rounds(config, events, state, rounds=3)

            self.assertEqual(state["queue"]["events"]["wake-1"]["status"], "failed")
            self.assertEqual(state["queue"]["events"]["wake-2"]["status"], "started")
            self.assertEqual(len(self.runs), 1)
            self.assertEqual(self._work_runs(config_dir), 1)
            self.assertIn('"result": "work done"', self.runs[0]["output"])
            self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", self.runs[0]["env"])
            [worker] = state["workers"].values()
            self.assertEqual((worker["mode"], worker["queue_event_id"]), ("claude_cli", "wake-2"))
            started = [entry for entry in self._activity(config) if entry["type"] == "worker_started"]
            self.assertEqual(len(started), 1)
            self.assertEqual(len(list(self._copy_record(status_root).iterdir())), 1)

    def test_cached_ready_does_not_requeue_logged_out_inbox_until_recovery(self) -> None:
        self._check_cached_inbox(shared=False)

    def test_shared_slot_rechecks_the_logical_provider_before_requeue(self) -> None:
        # Either provider may own the slot, and the slot's own login says
        # nothing about the recovery of the one that delivers.
        for logical in ("claude", "claude2"):
            for other_mode in ("renew", "logged_out"):
                with self.subTest(logical=logical, slot_login_at_recovery=other_mode):
                    self.runs.clear()
                    self._check_cached_inbox(shared=True, logical=logical, other_mode=other_mode)

    def _check_cached_inbox(self, *, shared: bool, logical: str = "claude", other_mode: str = "renew") -> None:
        import runtime_state

        with tempfile.TemporaryDirectory(dir=self.root) as tmpdir:
            root = Path(tmpdir)
            config, slot, events, state = self._queue_case(root, renewed=False)
            self._cache_ready_report(config, root)
            if shared:
                physical = "claude2" if logical == "claude" else "claude"
                other = self._slot(f"{root.name}-{physical}", **self._lapsed("fresh"))
                config["providers"] = {
                    logical: config["providers"]["claude"],
                    **self._config({physical: other})["providers"],
                }
                config["agents"] = {
                    logical: {"provider": logical, "adapter": "claude_cli", "worker_slots": ["claude_slot_1"]},
                    "claude_slot_1": {
                        "dispatch_slot_for": logical, "provider": physical, "adapter": "claude_cli",
                    },
                }
                # Both aliases are registered under the same logical account.
                config["account_pools"] = {"shared": {"enabled": True, "max_concurrent": 1}}
                for entry in config["agents"].values():
                    entry["account_pool"] = "shared"
                events[0].update(
                    target_agent=logical, provider=logical,
                    message="do the task", context_files=[], metadata={"workspace_path": str(root)},
                )
                (root / "ai-status.json").write_text(
                    json.dumps({"tasks": [{"id": "Q-1", "owner": logical, "status": "in_progress"}]}), encoding="utf-8"
                )
                adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
                cached = {agent: adapter.capability(agent).as_dict() for agent in config["agents"]}
                self.assertTrue(all(entry["can_auto_deliver"] for entry in cached.values()))
                Path(config["paths"]["provider_capabilities"]).write_text(
                    json.dumps({"agent_adapters": cached}), encoding="utf-8"
                )
            queue = root / "queue.jsonl"
            queue.write_text(json.dumps(events[0]) + "\n", encoding="utf-8")
            config["paths"]["event_queue"] = str(queue)
            (slot / "mode").write_text("logged_out", encoding="utf-8")
            inbox_runs = []
            for _ in range(4):
                self._queue_rounds(config, events, state, rounds=1, cached_report=True, pid_alive=None)
                state = runtime_state.load_runtime_state(config)
                [worker] = state["workers"].values()
                inbox_runs.append(worker["run_id"])

            self.assertEqual(worker["agent_id"], "claude_slot_1" if shared else "claude")
            self.assertEqual(worker["provider"], logical)
            self.assertEqual(self._work_runs(slot), 0)
            self.assertEqual(self.runs, [])
            self.assertEqual(len(set(inbox_runs)), 1)
            self.assertEqual(state["queue"]["events"]["wake-1"]["attempt_count"], 1)
            self.assertEqual((worker["status"], worker["mode"]), ("manual_pending", "file_inbox"))
            types = [a["type"] for a in self._activity(config)]
            self.assertEqual(types.count("worker_started"), 1)
            self.assertEqual(types.count("worker_requeued"), 0)
            self.assertTrue((root / ".llm-inbox" / f"{worker['agent_id']}.md").is_file())
            self.assertFalse(self._copy_record(root).exists())

            if shared:
                (other / "mode").write_text(other_mode, encoding="utf-8")
            (slot / "mode").write_text("renew", encoding="utf-8")
            self._queue_rounds(config, events, state, rounds=1, cached_report=True, pid_alive=None)
            self.assertEqual(self._work_runs(slot), 0)
            self._authorize_retry(config, worker["run_id"])
            self._queue_rounds(config, events, state, rounds=1, cached_report=True, pid_alive=None)
            self._queue_rounds(config, events, state, rounds=2, cached_report=True, pid_alive=True)
            if shared:
                self.assertEqual(self._work_runs(other), 0)
            self.assertEqual([a["type"] for a in self._activity(config)].count("worker_requeued"), 1)
            self.assertEqual(self._work_runs(slot), 1)
            self.assertEqual(len(self.runs), 1)
            self.assertEqual(self.runs[0]["returncode"], 0)
            self.assertIn('"result": "work done"', self.runs[0]["output"])
            self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", self.runs[0]["env"])
            self.assertEqual(state["queue"]["events"]["wake-1"]["status"], "started")
            self.assertNotIn("sk-ant-oat01-old", json.dumps(state) + json.dumps(self._activity(config)))

    def test_hung_login_status_fails_the_wake_once_then_delivers_once_after_it_answers(self) -> None:
        """A status check that hangs is no missing login, so the wake-up is not cycled through the inbox.

        The report was taken while the slot was ready and is not refreshed, so
        every tick still sees it ready; only the launch finds the check hanging.
        """
        with tempfile.TemporaryDirectory(dir=self.root) as tmpdir:
            status_root = Path(tmpdir)
            config, config_dir, events, state = self._queue_case(status_root, renewed=False)
            self._cache_ready_report(config, status_root)
            (config_dir / "mode").write_text("hang", encoding="utf-8")
            checks_before = self._status_checks(config_dir)
            with mock.patch.object(common, "CLAUDE_AUTH_STATUS_TIMEOUT_SECONDS", 0.5):
                reports = self._queue_rounds(config, events, state, rounds=4, cached_report=True, pid_alive=None)

            self.assertTrue(all(report["can_auto_deliver"] for report in reports))
            record = state["queue"]["events"]["wake-1"]
            self.assertEqual(record["status"], "failed")
            self.assertEqual(record["attempt_count"], 1)
            self.assertIn(LOGIN_STATUS_UNANSWERED, record["error"])
            self.assertEqual(state["workers"], {})
            self.assertEqual(self._status_checks(config_dir), checks_before + 1)
            self.assertEqual(self.runs, [])
            self.assertEqual(self._work_runs(config_dir), 0)
            self.assertFalse((status_root / ".llm-inbox").exists())
            activity = self._activity(config)
            self.assertEqual([entry["type"] for entry in activity], ["worker_failed"])
            self.assertNotIn("not authenticated", json.dumps(activity))
            self.assertNotIn("sk-ant-oat01-old", json.dumps(activity) + json.dumps(state))

            # Once the check answers, the next wake-up runs the CLI once.
            (config_dir / "mode").write_text("renew", encoding="utf-8")
            self._authorize_retry(config, "wake-1")
            events.append(dict(events[0], event_id="wake-2"))
            self._queue_rounds(config, events, state, rounds=3, cached_report=True)

            self.assertEqual(state["queue"]["events"]["wake-1"]["status"], "failed")
            self.assertEqual(state["queue"]["events"]["wake-2"]["status"], "started")
            self.assertEqual(len(self.runs), 1)
            self.assertEqual(self._work_runs(config_dir), 1)
            self.assertIn('"result": "work done"', self.runs[0]["output"])
            self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", self.runs[0]["env"])
            [worker] = state["workers"].values()
            self.assertEqual((worker["mode"], worker["queue_event_id"]), ("claude_cli", "wake-2"))
            types = [entry["type"] for entry in self._activity(config)]
            self.assertEqual(types.count("worker_started"), 1)
            self.assertNotIn("worker_requeued", types)
            self.assertFalse((status_root / ".llm-inbox").exists())

    def test_held_back_slot_reads_as_unavailable_to_its_account_pool(self) -> None:
        """Neither held-back reason is read as an inbox fallback or a missing login."""
        import supervisor

        expected = {
            "record_unreadable": (LOGIN_RECORD_HELD_BACK, "unavailable"),
            "status_unanswered": (LOGIN_STATUS_UNANSWERED, "unavailable"),
            # A real missing login keeps its own lifecycle and inbox policy.
            "logged_out": ("not authenticated", "auth_blocked"),
        }
        for case, (reason, lifecycle) in expected.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory(dir=self.root) as tmpdir:
                status_root = Path(tmpdir)
                config, config_dir, _, _ = self._queue_case(status_root, renewed=case == "record_unreadable")
                config["account_pools"] = {"claude_main": {"max_concurrent": 1, "state": "healthy"}}
                config["agents"]["claude"]["account_pool"] = "claude_main"
                restore = None
                if case == "record_unreadable":
                    restore = self._break_copy_record(status_root, "lookup")
                else:
                    (config_dir / "mode").write_text("hang" if case == "status_unanswered" else "logged_out", encoding="utf-8")
                try:
                    with mock.patch.object(common, "CLAUDE_AUTH_STATUS_TIMEOUT_SECONDS", 0.5):
                        capability = ClaudeCLIAdapter(config=config, provider_capabilities={}).capability("claude")
                finally:
                    if restore is not None:
                        restore.chmod(0o755)
                report = {"agent_adapters": {"claude": capability.as_dict()}}

                self.assertFalse(capability.can_auto_deliver)
                self.assertIn(reason, capability.notes)
                self.assertEqual(capability.delivery_mode, "file_inbox" if case == "logged_out" else "claude_cli")
                state_name, entry = supervisor.account_pool_runtime_state(
                    config, {"workers": {}}, "claude", provider_report=report
                )
                self.assertEqual(state_name, lifecycle)
                self.assertEqual(entry["effective_concurrency"], 0)

    def test_unreadable_copy_record_is_reported_apart_from_a_missing_login(self) -> None:
        for case in ("record_unreadable", "logged_out"):
            with self.subTest(case=case), tempfile.TemporaryDirectory(dir=self.root) as tmpdir:
                status_root = Path(tmpdir)
                config, config_dir, events, state = self._queue_case(
                    status_root, renewed=case == "record_unreadable"
                )
                runs_before = self._work_runs(config_dir)
                self.runs.clear()
                restore = None
                if case == "record_unreadable":
                    restore = self._break_copy_record(status_root, "lookup")
                else:
                    (config_dir / "mode").write_text("logged_out", encoding="utf-8")
                try:
                    [report] = self._queue_rounds(config, events, state, rounds=1)
                    adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
                    request = DeliveryRequest(agent_id="claude", provider="claude", delivery_mode="claude_cli", message="do the task")
                    with mock.patch("adapters.base.spawn_background_process", side_effect=self._fake_spawn):
                        result = adapter.deliver(request)
                finally:
                    if restore is not None:
                        restore.chmod(0o755)

                self.assertFalse(report["can_auto_deliver"])
                record = state["queue"]["events"]["wake-1"]
                self.assertEqual(record["status"], "failed")
                [skipped] = self._activity(config)
                self.assertEqual(skipped["type"], "wake_skipped")
                self.assertEqual(self.runs, [])
                self.assertEqual(self._work_runs(config_dir), runs_before)
                if case == "record_unreadable":
                    # Probe, queue record and delivery all name the record, and
                    # none of them claims an inbox delivery that never happens.
                    for text in (report["notes"], record["error"], result.error):
                        self.assertIn("login-copy record could not be read or written", text)
                        self.assertNotIn("not authenticated", text)
                        self.assertNotIn("falls back to the workspace inbox", text)
                    self.assertEqual(report["delivery_mode"], "claude_cli")
                    self.assertFalse(result.ok)
                    self.assertIsNone(result.payload_path)
                else:
                    # A real missing login keeps its legitimate inbox policy.
                    self.assertIn("not authenticated", record["error"])
                    self.assertEqual(report["delivery_mode"], "file_inbox")
                    self.assertTrue(result.ok)
                    self.assertEqual(result.mode, "file_inbox")
                    self.assertIn("not authenticated, so inbox fallback was used", result.notes)
                self.assertNotIn("sk-ant-oat01-old", json.dumps(report) + json.dumps(state) + repr(result))

    def test_resume_takes_the_same_launch_gate_as_delivery(self) -> None:
        import worker_failure_policy

        for fault, renewed in self.RECORD_FAULTS:
            with (
                self.subTest(fault=fault, renewed=renewed),
                tempfile.TemporaryDirectory(dir=self.root) as tmpdir,
            ):
                status_root = Path(tmpdir)
                config, config_dir = self._copy_case(status_root, renewed=renewed)
                (status_root / "ai-status.json").write_text(json.dumps({"tasks": [{"id": "RES-1"}]}), encoding="utf-8")
                worker = {
                    "run_id": "run-1",
                    "session_id": "sess-1",
                    "provider": "claude",
                    "agent_id": "claude",
                    "task_id": "RES-1",
                    "request_snapshot": {"metadata": {"workspace_path": str(status_root), "status_root": str(status_root)}},
                }
                restore = self._break_copy_record(status_root, fault)
                try:
                    with mock.patch.object(
                        worker_failure_policy, "spawn_background_process", return_value=(mock.Mock(pid=77), None)
                    ) as spawn:
                        result = worker_failure_policy.resume_claude_worker(config, worker, {})
                finally:
                    if restore is not None:
                        restore.chmod(0o755)

                if fault == "none":
                    self.assertIsNotNone(result)
                    spawn.assert_called_once()
                    self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", spawn.call_args.kwargs["env"])
                    self.assertEqual(len(list(self._copy_record(status_root).iterdir())), 1)
                    continue
                self.assertIsNone(result)
                spawn.assert_not_called()
                self.assertNotIn("pid", worker)
                # worker_lifecycle fails a refused resume instead of leaving it waiting.
                self.assertIn("not resumed", worker["protected_resume_refused"])
                activity = self._activity(config)
                self.assertEqual([entry["type"] for entry in activity], ["worker_resume_login_unavailable"])
                self.assertNotIn("sk-ant-oat01-old", json.dumps(activity))

    def test_approved_resume_refused_by_the_launch_gate_is_failed_not_reported_resumed(self) -> None:
        """The poll that resumes an approved worker reports a resume only when one started."""
        import runtime_state
        import supervisor
        import worker_failure_policy

        for fault, live in (("write", False), ("none", False), ("write", True)):
            with self.subTest(fault=fault, live=live), tempfile.TemporaryDirectory(dir=self.root) as tmpdir:
                status_root = Path(tmpdir)
                config, config_dir = self._copy_case(status_root, renewed=False)
                status = {"tasks": [{"id": "RES-1", "owner": "claude", "status": "in_progress"}]}
                (status_root / "ai-status.json").write_text(json.dumps(status), encoding="utf-8")
                worker = {
                    "run_id": "run-1",
                    "status": "waiting_approval",
                    "session_id": "sess-1",
                    "provider": "claude",
                    "agent_id": "claude",
                    "task_id": "RES-1",
                    "queue_event_id": "evt-1",
                    "retry_count": 0,
                    "attempt_count": 1,
                    "request_snapshot": {
                        "metadata": {"workspace_path": str(status_root), "status_root": str(status_root)}
                    },
                }
                state = {
                    "workers": {"run-1": worker},
                    "queue": {"events": {"evt-1": {"status": "manual_pending"}}},
                    "provider_guardrails": {"dispatch_pauses": {}, "task_failure_streaks": {}},
                }
                approvals = {
                    "pending": [],
                    "history": [
                        {"approval_id": "ap-1", "worker_run_id": "run-1", "decision": "allow", "status": "resolved"}
                    ],
                }
                restore = self._break_copy_record(status_root, fault)
                try:
                    with (
                        mock.patch.object(supervisor, "load_approval_state", return_value=approvals),
                        mock.patch.object(supervisor, "load_status", return_value=status),
                        mock.patch.object(supervisor, "worker_matches_current_assignment", return_value=True),
                        mock.patch.object(supervisor, "higher_priority_ready_task_exists", return_value=False),
                        mock.patch.object(supervisor, "supersede_worker_without_execution_authority", return_value=False),
                        mock.patch.object(supervisor, "console_log"),
                        mock.patch.object(
                            worker_failure_policy, "spawn_background_process", return_value=(mock.Mock(pid=77), None)
                        ) as spawn,
                    ):
                        if live:
                            # `tool_deferred` ended the turn, but the process is still closing.
                            tool_use = {"id": "toolu-1", "name": "Bash", "input": {"command": "docker ps"}}
                            worker["deferred_tool_use"] = tool_use
                            approvals["history"][0].update(
                                tool_use_id=tool_use["id"], tool_name=tool_use["name"], tool_input=tool_use["input"]
                            )
                            queue = status_root / "queue.jsonl"
                            queue.write_text(json.dumps({"event_id": "evt-1", "task_id": "RES-1"}) + "\n")
                            config["paths"]["event_queue"] = str(queue)
                            with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]) as runner:
                                try:
                                    worker["pid"] = runner.pid
                                    supervisor.poll_workers(config, state, {})
                                    runtime_state.save_runtime_state(config, state)
                                    state = runtime_state.load_runtime_state(config)
                                    supervisor.poll_workers(config, state, {})
                                    self.assertIsNone(runner.poll())
                                    self.assertEqual(state["workers"]["run-1"]["pid"], runner.pid)
                                    self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "manual_pending")
                                    spawn.assert_not_called()
                                finally:
                                    runner.terminate()
                        supervisor.poll_workers(config, state, {})
                finally:
                    if restore is not None:
                        restore.chmod(0o755)

                types = [entry["type"] for entry in self._activity(config)]
                if fault == "none":
                    spawn.assert_called_once()
                    self.assertEqual(state["workers"]["run-1"]["status"], "running")
                    self.assertIn("worker_resumed", types)
                    self.assertNotIn("worker_failed", types)
                    continue
                spawn.assert_not_called()
                self.assertEqual(self._work_runs(config_dir), 0)
                settled = state["workers"]["run-1"]
                self.assertEqual(settled["status"], "failed")
                self.assertNotIn("protected_resume_refused", settled)
                self.assertEqual(state["queue"]["events"]["evt-1"]["status"], "failed")
                self.assertNotIn("worker_resumed", types)
                self.assertEqual(
                    [t for t in types if t.startswith("worker_")],
                    ["worker_resume_login_unavailable", "worker_failed"],
                )
                self.assertNotIn("sk-ant-oat01-old", json.dumps(self._activity(config)) + json.dumps(state))

    def test_malformed_login_file_reaches_the_unavailable_flow(self) -> None:
        for content in ("[1]", "not json", '{"claudeAiOauth": [1]}'):
            for case, mode, cli in (
                ("cli_missing", "renew", str(self.root / "bin" / "absent")),
                ("logged_out", "logged_out", str(self.cli)),
                ("logged_in", "renew", str(self.cli)),
            ):
                for parent_token in ("", "sk-ant-oat01-parent"):
                    with (
                        self.subTest(content=content, case=case, parent_token=bool(parent_token)),
                        tempfile.TemporaryDirectory(dir=self.root) as tmpdir,
                        mock.patch.object(common.time, "sleep"),
                    ):
                        config_dir = self._slot(Path(tmpdir).name, mode=mode)
                        (config_dir / ".credentials.json").write_text(content, encoding="utf-8")
                        config = self._config({"claude": config_dir}, runtime_extra={"claude": {"cli": cli}})
                        # The token is another profile's, so it is no login here.
                        capability, result, spawn = self._deliver(
                            config, "claude", os_env={"CLAUDE_CODE_OAUTH_TOKEN": parent_token}
                        )

                        self.assertFalse(capability.can_auto_deliver)
                        self.assertFalse(result.ok)
                        self.assertFalse(result.auto_delivered)
                        self.assertIn("inbox fallback is disabled", result.error or "")
                        spawn.assert_not_called()
                        self.assertEqual(self._work_runs(config_dir), 0)
                        self.assertEqual((config_dir / ".credentials.json").read_text(encoding="utf-8"), content)

    def test_unrenewable_or_missing_login_never_starts_work(self) -> None:
        cases = {
            "no_refresh_token": {"accessToken": "sk-ant-oat01-old", "expiresAt": self.now_ms - 60_000},
            "refresh_expired": {
                "accessToken": "sk-ant-oat01-old",
                "refreshToken": "old-refresh",
                "expiresAt": self.now_ms - 60_000,
                "refreshTokenExpiresAt": self.now_ms - 60_000,
            },
            "logged_out": {},
        }
        for name, oauth in cases.items():
            with self.subTest(case=name):
                config_dir = self._slot(f"claude-{name}", **oauth)
                before = (config_dir / ".credentials.json").read_bytes() if oauth else None
                capability, result, spawn = self._deliver(self._config({"claude": config_dir}), "claude")

                self.assertFalse(capability.can_auto_deliver)
                self.assertFalse(result.ok)
                self.assertFalse(result.auto_delivered)
                self.assertIn("not authenticated", result.error or "")
                spawn.assert_not_called()
                self.assertEqual(self._work_runs(config_dir), 0)
                if before is not None:
                    self.assertEqual((config_dir / ".credentials.json").read_bytes(), before)
                self._assert_no_secret(result)

    def test_hung_auth_status_is_not_ready_and_starts_no_work(self) -> None:
        for inbox_fallback in (False, True):
            with self.subTest(inbox_fallback=inbox_fallback):
                config_dir = self._slot(
                    f"claude-{inbox_fallback}",
                    mode="hang",
                    accessToken="sk-ant-oat01-fresh",
                    expiresAt=self.now_ms + 3_600_000,
                )
                config = self._config({"claude": config_dir}, inbox_fallback=inbox_fallback)
                with mock.patch.object(common, "CLAUDE_AUTH_STATUS_TIMEOUT_SECONDS", 0.5):
                    capability, result, spawn = self._deliver(config, "claude")
                self.assertFalse(capability.can_auto_deliver)
                self.assertFalse(result.ok)
                spawn.assert_not_called()
                self.assertEqual(self._work_runs(config_dir), 0)
                # Unavailable, not logged out: no inbox run, whatever the policy.
                for text in (capability.notes, result.error):
                    self.assertIn(LOGIN_STATUS_UNANSWERED, text)
                    self.assertNotIn("not authenticated", text)
                self.assertEqual(capability.delivery_mode, "claude_cli")
                self.assertEqual(result.mode, "claude_cli")
                self.assertIsNone(result.payload_path)
                self._assert_no_secret(result)

    def test_inbox_only_delivery_is_not_reported_as_started_work(self) -> None:
        config_dir = self._slot("claude", accessToken="sk-ant-oat01-old", expiresAt=self.now_ms - 60_000)
        workspace = self.root / "worktree"
        workspace.mkdir()
        config = self._config({"claude": config_dir}, inbox_fallback=True)
        adapter = ClaudeCLIAdapter(config=config, provider_capabilities={})
        request = DeliveryRequest(
            agent_id="claude",
            provider="claude",
            delivery_mode="claude_cli",
            message="do the task",
            metadata={"workspace_path": str(workspace)},
        )
        with mock.patch("adapters.base.spawn_background_process", side_effect=self._fake_spawn) as spawn:
            capability = adapter.capability("claude")
            result = adapter.deliver(request)

        self.assertFalse(capability.can_auto_deliver)
        self.assertEqual(capability.delivery_mode, "file_inbox")
        self.assertEqual(result.mode, "file_inbox")
        self.assertFalse(result.auto_delivered)
        self.assertTrue(result.manual_confirmation_required)
        spawn.assert_not_called()
        self.assertEqual(self._work_runs(config_dir), 0)

    def test_revoked_login_or_quota_fails_the_single_run_into_existing_classification(self) -> None:
        import worker_failure_policy

        for mode, expected_kind in (("revoked", "auth"), ("quota", "quota_terminal")):
            with self.subTest(mode=mode):
                self.runs.clear()
                config_dir = self._slot(
                    f"claude-{mode}",
                    mode=mode,
                    accessToken="sk-ant-oat01-old",
                    refreshToken="old-refresh",
                    expiresAt=self.now_ms - 60_000,
                )
                config = self._config({"claude": config_dir})
                capability, result, spawn = self._deliver(config, "claude")

                # Offline the login still looks renewable, so exactly one run starts.
                self.assertTrue(capability.can_auto_deliver)
                self.assertTrue(result.ok)
                spawn.assert_called_once()
                self.assertEqual(self._work_runs(config_dir), 1)
                run = self.runs[0]
                self.assertNotEqual(run["returncode"], 0)
                self.assertNotIn("work done", run["output"])
                classified = worker_failure_policy.classify_worker_failure(
                    config, {"provider": "claude", "agent_id": "claude"}, run["output"]
                )
                self.assertEqual(classified["kind"], expected_kind)
                self.assertFalse(classified["transient"])


if __name__ == "__main__":
    unittest.main()
