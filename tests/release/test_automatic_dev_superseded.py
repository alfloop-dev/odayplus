"""A verified dev commit still releases after dev has moved on, and only forward."""

from __future__ import annotations

import json
import re
from functools import cache

import pytest
import yaml

from delivery_toolchain.release import automatic_dev as auto
from tests.release.test_automatic_dev_deployment import (
    REPO,
    ROOT,
    ci,
    deploy_run,
    dev_manifest,
    fake_api,
)
from tests.release.test_release_manifest import (
    REAL_CANDIDATE_SHA,
    SECOND_REAL_CANDIDATE_SHA,
    sources_off_manifest,
)

# dev history, oldest first. The two real commits carry admissible manifests.
OLD, CANDIDATE = REAL_CANDIDATE_SHA, SECOND_REAL_CANDIDATE_SHA
NEWER, TIP = "b" * 40, "c" * 40
HISTORY = [OLD, CANDIDATE, NEWER, TIP]
STRANGER = "f" * 40  # never on dev
CHECKPOINTS = ["preflight", "recovery", "admit", "deploy-check"]


def compare(older, newer):
    if older not in HISTORY or newer not in HISTORY:
        return "diverged"
    distance = HISTORY.index(newer) - HISTORY.index(older)
    return "ahead" if distance > 0 else "behind" if distance else "identical"


@cache
def built_manifest():
    """This run's build output for the candidate, with all four immutable images."""
    return sources_off_manifest(
        candidate_sha=CANDIDATE,
        components={name: {"image": f"registry.example.invalid/{name}@sha256:" + str(i) * 64}
                    for i, name in enumerate(auto.COMPONENTS, 1)},
        release_profile={"name": "dev-admin", "target_environment": "dev",
                         "model_readiness": "not_claimed"})


@cache
def deployed_manifest(sha):
    return dev_manifest(sha)


def auto_run(sha, **change):
    return deploy_run(**{"display_title": f"Runtime Release dev auto {sha}",
                         "status": "completed", "conclusion": "success", **change})


@pytest.fixture
def world(monkeypatch, tmp_path):
    """GitHub facts behind every entry point; ``dispatches`` records each request."""
    class World:
        tip, deployed, runs, dispatches = TIP, OLD, None, []
        ci_run = {**ci(), "head_sha": CANDIDATE}
        protected = True
        compare_error = False
        output = tmp_path / "output"

        def api(self, path, **kwargs):
            if path == "actions/workflows/deploy-dev.yml/dispatches":
                self.dispatches.append(kwargs["data"])
                return None
            if path == "branches/dev":
                return {"protected": self.protected, "commit": {"sha": self.tip}}
            if path == "actions/runs/100":
                return self.ci_run
            if match := re.fullmatch(r"compare/(\w{40})\.\.\.(\w{40})\?per_page=1", path):
                if self.compare_error:
                    raise auto.Refused("GitHub read/dispatch failed; inspect Actions permissions and retry.")
                return {"status": compare(*match.groups())}
            runs = self.runs
            if runs is None:
                runs = [auto_run(self.deployed)] if self.deployed else []
            manifest = deployed_manifest(self.deployed) if self.deployed else None
            return fake_api(manifest, runs=runs)(path, **kwargs)

        def dispatch(self, candidate=CANDIDATE):
            monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
            monkeypatch.setenv("GITHUB_SHA", candidate)
            return auto.main(["dispatch", "--candidate", candidate])

        def checkpoint(self, action, candidate=CANDIDATE, dispatched_at=TIP):
            monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
            monkeypatch.setenv("GITHUB_SHA", dispatched_at)
            manifest = built_manifest()
            for name, component in manifest["components"].items():
                monkeypatch.setenv(name.upper() + "_IMAGE", component["image"])
            path = tmp_path / "RELEASE_MANIFEST.json"
            path.write_text(json.dumps(manifest))
            return auto.main([action, "--candidate", candidate, "--environment", "dev",
                              "--ci-run-id", "100", "--directory", str(tmp_path / "authority"),
                              "--manifest", str(path), "--digest", manifest["manifest_digest"]])

    for key, value in {
        "GITHUB_REPOSITORY": REPO, "GITHUB_REF": "refs/heads/dev", "GITHUB_RUN_ID": "200",
        "GITHUB_RUN_ATTEMPT": "1", "GITHUB_OUTPUT": str(World.output),
        "GITHUB_WORKFLOW_REF": f"{REPO}/{auto.WORKFLOW}@refs/heads/dev",
        "ODP_CLOUD_RUN_VPC_EGRESS": "all-traffic",
    }.items():
        monkeypatch.setenv(key, value)
    state = World()
    state.dispatches = []
    monkeypatch.setattr(auto, "api", state.api)
    return state


def test_verified_commit_is_requested_once_after_dev_moved_on(world, capsys):
    assert world.dispatch() == 0
    assert [request["inputs"]["release_sha"] for request in world.dispatches] == [CANDIDATE]
    request = world.dispatches[0]
    assert request["ref"] == "dev"
    assert request["inputs"]["phase"] == "auto"
    assert request["inputs"]["environment"] == "dev"
    assert request["inputs"]["auto_ci_run_id"] == "200"
    assert "not a deployment success receipt" in capsys.readouterr().out


@pytest.mark.parametrize("action", CHECKPOINTS)
def test_superseded_candidate_passes_every_checkpoint_when_newer_than_deployed(world, action, tmp_path):
    assert world.checkpoint(action) == 0
    if action == "preflight":
        assert "proceed=true" in world.output.read_text()
    if action == "recovery":
        rollback = json.loads((tmp_path / "authority" / "previous-release.json").read_text())
        assert rollback["candidate_sha"] == OLD


def test_dev_moving_on_during_the_release_does_not_stop_it(world):
    # Dispatched while the candidate was the tip; dev moved between checkpoints.
    for tip, action in zip([CANDIDATE, NEWER, NEWER, TIP], CHECKPOINTS, strict=True):
        world.tip = tip
        assert world.checkpoint(action, dispatched_at=CANDIDATE) == 0


# "deploy-check" matters on its own: rerunning only the failed deploy job of an
# old run skips preflight and recovery.
@pytest.mark.parametrize("action", ["preflight", "recovery", "deploy-check"])
def test_candidate_older_than_the_deployed_release_is_refused(world, action, capsys, monkeypatch):
    monkeypatch.setattr(auto, "previous_deployment",
                        lambda: ({"candidate_sha": NEWER}, deploy_run()))
    assert world.checkpoint(action) == 1
    assert (f"refused: Candidate {CANDIDATE} is not newer than the deployed dev release {NEWER};"
            in capsys.readouterr().out)
    assert not world.output.exists()


def test_deployed_release_off_dev_history_cannot_prove_the_candidate_newer(world, capsys, monkeypatch):
    monkeypatch.setattr(auto, "previous_deployment",
                        lambda: ({"candidate_sha": STRANGER}, deploy_run()))
    assert world.checkpoint("preflight") == 1
    assert "is not newer than the deployed dev release" in capsys.readouterr().out


@pytest.mark.parametrize("action", ["dispatch", *CHECKPOINTS])
def test_candidate_off_dev_history_is_refused(world, action, capsys):
    world.ci_run = {**ci(), "head_sha": STRANGER}
    code = (world.dispatch(STRANGER) if action == "dispatch"
            else world.checkpoint(action, STRANGER, dispatched_at=STRANGER))
    assert code == 1
    assert "Candidate is not on the dev history." in capsys.readouterr().out
    assert world.dispatches == []
    assert not world.output.exists()


def test_dispatch_commit_must_contain_the_candidate(world, capsys):
    # The policy code runs from the dispatch commit; an older one is not proof.
    assert world.checkpoint("preflight", dispatched_at=OLD) == 1
    assert "Release must be dispatched from dev" in capsys.readouterr().out


@pytest.mark.parametrize("action", ["dispatch", *CHECKPOINTS])
def test_unreadable_history_refuses(world, action):
    world.compare_error = True
    assert (world.dispatch() if action == "dispatch" else world.checkpoint(action)) == 1
    assert world.dispatches == []
    assert not world.output.exists()


@pytest.mark.parametrize("action", CHECKPOINTS)
@pytest.mark.parametrize("change", [
    {"head_sha": TIP}, {"conclusion": "failure"}, {"event": "pull_request"},
    {"head_branch": "main"}, {"path": ".github/workflows/fake.yml"},
])
def test_superseded_candidate_still_needs_its_own_green_dev_ci(world, action, change):
    world.ci_run = {**world.ci_run, **change}
    assert world.checkpoint(action) == 1


@pytest.mark.parametrize("action", ["dispatch", *CHECKPOINTS])
def test_superseded_candidate_still_needs_protected_dev(world, action):
    world.protected = False
    assert (world.dispatch() if action == "dispatch" else world.checkpoint(action)) == 1
    assert world.dispatches == []


def test_already_deployed_superseded_candidate_is_not_built_again(world):
    world.deployed = CANDIDATE
    assert world.checkpoint("preflight") == 0
    assert "proceed=false" in world.output.read_text()


def test_first_release_of_a_superseded_candidate_keeps_the_absence_probe(world):
    world.deployed = None
    assert world.checkpoint("recovery") == 0
    assert "initial_release=true" in world.output.read_text()


@pytest.mark.parametrize("status", ["queued", "pending", "waiting", "in_progress"])
@pytest.mark.parametrize("requested", [CANDIDATE, NEWER, TIP])
def test_late_ci_never_displaces_an_unfinished_covering_release(world, capsys, status, requested):
    # The lane keeps a single pending run, so a late older request would cancel it.
    world.runs = [auto_run(requested, status=status, conclusion=None), auto_run(OLD, id=80)]
    assert world.dispatch() == 0
    assert world.dispatches == []
    assert f"dev release {requested} already covers this commit" in capsys.readouterr().out


def test_late_ci_does_not_request_a_release_older_than_the_last_success(world):
    world.runs = [auto_run(NEWER)]
    assert world.dispatch() == 0
    assert world.dispatches == []


@pytest.mark.parametrize("runs", [
    [auto_run(OLD, status="in_progress", conclusion=None)],
    [auto_run(NEWER, conclusion="failure"), auto_run(OLD, id=80)],
    [auto_run(NEWER, conclusion="cancelled"), auto_run(OLD, id=80)],
    [auto_run(NEWER, display_title=f"Runtime Release dev build {NEWER}")],
    [auto_run(NEWER, display_title=f"Runtime Release staging deploy {NEWER}")],
])
def test_newer_commit_queues_behind_an_older_or_failed_release(world, runs):
    world.runs = runs
    assert world.dispatch() == 0
    assert [request["inputs"]["release_sha"] for request in world.dispatches] == [CANDIDATE]


def test_newer_release_follows_the_superseded_one(world):
    # The superseded candidate is live; the queued newer commit moves dev forward.
    world.deployed = CANDIDATE
    world.ci_run = {**ci(), "head_sha": NEWER}
    for action in ("preflight", "recovery", "deploy-check"):
        assert world.checkpoint(action, NEWER) == 0
    assert "proceed=true" in world.output.read_text()


def test_deploys_share_one_lane_that_never_cancels_a_running_one():
    lane = yaml.safe_load((ROOT / auto.WORKFLOW).read_text())["concurrency"]
    assert lane["cancel-in-progress"] is False
    assert lane["group"] == ("runtime-release-${{ inputs.environment }}-"
                             "${{ inputs.phase == 'build' && 'build' || 'deploy' }}")
