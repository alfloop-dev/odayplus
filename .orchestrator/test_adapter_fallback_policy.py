from __future__ import annotations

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

import common
import provider_permissions
from adapters.base import BaseAdapter, DeliveryCapability, DeliveryRequest
from adapters.claude_cli import ClaudeCLIAdapter
from adapters.codex import CodexAdapter
from adapters.file_inbox import FileInboxAdapter
from common import delivery_runtime_env


class AdapterFallbackPolicyTests(unittest.TestCase):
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
            mock.patch.object(common.urllib.request, "urlopen") as urlopen,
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


if __name__ == "__main__":
    unittest.main()
