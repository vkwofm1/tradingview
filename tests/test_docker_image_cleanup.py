from datetime import datetime, timedelta, timezone
import importlib
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
cleanup = importlib.import_module("docker_image_cleanup")

NOW = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
A, B = "a" * 20, "b" * 20
SOURCE = f"ops-source-{A}:latest"
CHECK = f"ops-check-{A}-verification:latest"


@pytest.fixture(autouse=True)
def sources(monkeypatch):
    monkeypatch.setattr(cleanup, "source_exists", lambda repo, commit: commit != "gone")


def image(name, tags=(), parent="", hours=100, digests=(), order=0, size=10_000_000):
    named = (NOW - timedelta(hours=hours)).isoformat() if tags and hours is not None else "0001-01-01T00:00:00Z"
    return {"Id": name, "RepoTags": list(tags), "RepoDigests": list(digests), "Parent": parent, "Size": size,
            "Created": f"2026-12-01T00:00:{order:02d}Z", "Metadata": {"LastTagTime": named}}


def receipt(root, identity, state="failed", commit="c1"):
    path = root / identity / commit / f"ops-release-{identity}"
    path.mkdir(parents=True)
    if state:
        (path / "result.json").write_text(json.dumps({"state": state}))


def planned(root, *items, protected=()):
    removals, kept = cleanup.plan({item["Id"]: item for item in items}, set(protected), root, root, NOW)
    return [item["id"] for item in removals], dict(kept)


def test_old_failed_check_is_removed_child_first_with_its_unnamed_steps(tmp_path):
    receipt(tmp_path, A)
    items = [image("base", ["python:3.12"], digests=["python@sha256:1"]), image("step", parent="base", order=1),
             image("source", [SOURCE], "step", order=2), image("step2", parent="source", order=3),
             image("check", [CHECK], "step2", order=4)]
    assert planned(tmp_path, *items) == (["check", "source"], {"not_release_check": 1})


@pytest.mark.parametrize("tags,digests", [
    (["ghcr.io/vkwofm1/aibitcoin:local-rollback-kis"], []), (["ranked-budget:kis"], []), ([], []),
    ([], ["ghcr.io/vkwofm1/aibitcoin@sha256:1"]), ([SOURCE, "keep:me"], []), ([SOURCE], ["repo@sha256:1"]),
    ([f"ops-source-{A}:v2"], []), ([f"registry/ops-source-{A}:latest"], []), ([f"ops-check-{A}-other:latest"], []),
])
def test_other_images_are_never_candidates(tmp_path, tags, digests):
    receipt(tmp_path, A)
    assert planned(tmp_path, image("x", tags, digests=digests)) == ([], {"not_release_check": 1})


@pytest.mark.parametrize("states", [[], ["complete"], [None], ["failed", None], ["failed", "complete"]])
def test_only_builds_whose_every_attempt_failed_are_eligible(tmp_path, states):
    for number, state in enumerate(states):
        receipt(tmp_path, A, state, f"c{number}")
    assert planned(tmp_path, image("x", [SOURCE])) == ([], {"build_not_failed": 1})


def test_image_whose_source_commit_is_gone_is_kept(tmp_path):
    receipt(tmp_path, A)
    receipt(tmp_path, A, commit="gone")
    assert planned(tmp_path, image("x", [SOURCE])) == ([], {"source_unavailable": 1})


def test_image_named_by_a_rollback_revision_is_kept(tmp_path, monkeypatch):
    receipt(tmp_path, A)
    answers = [f'{{"image": "docker.io/library/{SOURCE}"}}', "server-0", "{}", "agent-0", "{}"]
    monkeypatch.setattr(cleanup, "command", lambda *args, timeout=60: answers.pop(0))
    protected = cleanup.cluster_images()
    assert planned(tmp_path, image("x", [SOURCE]), protected=protected) == ([], {"container_or_cluster": 1})


def test_shared_image_needs_every_release_to_have_failed(tmp_path):
    receipt(tmp_path, A)
    shared = image("x", [f"ops-check-{A}-baseline:latest", f"ops-check-{B}-baseline:latest"])
    assert planned(tmp_path, shared)[0] == []
    receipt(tmp_path, B)
    assert planned(tmp_path, shared)[0] == ["x"]


@pytest.mark.parametrize("hours,expected", [(72, ["x"]), (71.9, []), (-5, []), (None, [])])
def test_recent_or_unknown_age_is_kept(tmp_path, hours, expected):
    receipt(tmp_path, A)
    assert planned(tmp_path, image("x", [SOURCE], hours=hours))[0] == expected


def test_container_cluster_child_and_parent_references_protect(tmp_path):
    receipt(tmp_path, A)
    source = image("source", [SOURCE], "step", order=2)
    step = image("step", order=1)
    assert planned(tmp_path, step, source, protected=["source"])[1] == {"container_or_cluster": 1}
    assert planned(tmp_path, step, source, protected=["step"])[1] == {"protected_parent": 1}
    once_named = {**step, "Metadata": {"LastTagTime": NOW.isoformat()}}
    assert planned(tmp_path, once_named, source)[1] == {"protected_parent": 1}
    assert planned(tmp_path, step, source, image("child", ["mine:1"], "source", order=3))[1] == {
        "has_children": 1, "not_release_check": 1}


@pytest.fixture
def host(monkeypatch, tmp_path):
    receipt(tmp_path, A)
    state = {"images": {"x": image("x", [SOURCE])}, "containers": set(), "busy": [], "calls": [], "error": None}

    def command(*args, timeout=60):
        state["calls"].append(args)
        if state["error"]:
            raise RuntimeError(state["error"])
        for item in state["images"].values():
            item["RepoTags"] = [tag for tag in item["RepoTags"] if tag != args[-1]]
        return ""

    monkeypatch.setattr(cleanup, "command", command)
    monkeypatch.setattr(cleanup, "build_running", lambda: state["busy"].pop(0) if state["busy"] else False)
    monkeypatch.setattr(cleanup, "all_images", lambda: dict(state["images"]))
    monkeypatch.setattr(cleanup, "inspect_images", lambda ids: {key: state["images"][key] for key in ids})
    monkeypatch.setattr(cleanup, "container_images", lambda: state["containers"])
    monkeypatch.setattr(cleanup, "cluster_images", set)
    monkeypatch.setattr(cleanup, "release_repo", lambda: tmp_path)
    monkeypatch.setattr(cleanup, "image_usage", lambda: "1GB")
    state["run"] = lambda apply: cleanup.run(apply, tmp_path)
    return state


def test_dry_run_lists_without_removing(host):
    report = host["run"](False)
    assert [item["id"] for item in report["candidates"]] == ["x"]
    assert report["removed_tags"] == [] and host["calls"] == []


def test_apply_removes_by_tag_without_force(host):
    assert host["run"](True)["removed_tags"] == [SOURCE]
    assert host["calls"] == [(*cleanup.DOCKER, "image", "rm", SOURCE)]


def test_running_build_defers_before_and_between_removals(host):
    host["busy"] = [True]
    assert host["run"](True)["deferred"] and host["calls"] == []
    host["busy"] = [False, True]
    assert host["run"](True)["deferred"] and host["calls"] == []


def test_build_started_between_tags_keeps_the_rest(host, tmp_path):
    receipt(tmp_path, B)
    host["images"]["x"] = image("x", [SOURCE, f"ops-source-{B}:latest"])
    host["busy"] = [False, False, True]
    report = host["run"](True)
    assert report["deferred"] and report["removed_tags"] == [SOURCE] and len(host["calls"]) == 1


def test_image_changed_after_planning_is_kept(host, monkeypatch):
    monkeypatch.setattr(cleanup, "inspect_images", lambda ids: {"x": image("x", [SOURCE, "keep:me"])})
    assert host["run"](True)["deferred"] and host["calls"] == []


def test_container_created_after_planning_is_kept(host, monkeypatch):
    answers = [set(), {"x"}]
    monkeypatch.setattr(cleanup, "container_images", lambda: answers.pop(0))
    assert host["run"](True)["deferred"] and host["calls"] == []


def test_rollback_revision_created_after_planning_is_kept(host, monkeypatch):
    answers = [set(), {SOURCE.split(":")[0]}]
    monkeypatch.setattr(cleanup, "cluster_images", lambda: answers.pop(0))
    assert host["run"](True)["deferred"] and host["calls"] == []


def test_image_tagged_between_its_own_removals_keeps_the_rest(host, monkeypatch, tmp_path):
    receipt(tmp_path, B)
    host["images"]["x"] = image("x", [SOURCE, f"ops-source-{B}:latest"])
    answers = [host["images"]["x"], image("x", [f"ops-source-{B}:latest", "keep:me"])]
    monkeypatch.setattr(cleanup, "inspect_images", lambda ids: {"x": answers.pop(0)})
    report = host["run"](True)
    assert report["deferred"] and report["removed_tags"] == [SOURCE]


def test_all_tags_of_one_image_are_removed(host, tmp_path):
    receipt(tmp_path, B)
    host["images"]["x"] = image("x", [SOURCE, f"ops-source-{B}:latest"])
    assert host["run"](True)["removed_tags"] == [SOURCE, f"ops-source-{B}:latest"]


def test_docker_refusal_stops_and_fails(host, monkeypatch, tmp_path):
    host["error"] = "conflict"
    monkeypatch.setattr(sys, "argv", ["cleanup", "--apply"])
    monkeypatch.setattr(cleanup, "RECEIPTS", tmp_path)
    assert cleanup.main() == 1


def test_unavailable_cluster_prevents_any_removal(host, monkeypatch):
    def unavailable():
        raise RuntimeError("no cluster")

    monkeypatch.setattr(cleanup, "cluster_images", unavailable)
    with pytest.raises(RuntimeError):
        host["run"](True)
    assert host["calls"] == []


def test_missing_node_or_failed_command_is_an_error(monkeypatch):
    monkeypatch.setattr(cleanup, "command", lambda *args, timeout=60: "")
    with pytest.raises(RuntimeError):
        cleanup.cluster_images()


def test_missing_release_repository_is_an_error(monkeypatch):
    monkeypatch.setattr(cleanup, "command", lambda *args, timeout=60: "Environment=INVESTMENT_CODE_REPO=/nonexistent X=1")
    with pytest.raises(RuntimeError):
        cleanup.release_repo()


def test_command_failure_raises():
    with pytest.raises(RuntimeError):
        cleanup.command("false")
