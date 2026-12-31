"""Remove Docker images left by failed release checks on this host; dry run unless --apply."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import sys

DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
KUBECTL = ("/usr/local/bin/kubectl", "--context", "k3d-dev-cluster", "--request-timeout=30s")
WORKLOADS = "pods,replicasets,deployments,statefulsets,daemonsets,cronjobs,jobs,controllerrevisions"
RECEIPTS = Path.home() / ".local/state/investment-ops/local-builds"
RELEASE_UNITS = "investment-local-*.service"
RELEASE_SERVICE = "investment-code-release.service"
MIN_AGE = timedelta(hours=72)
CHECK_TAG = re.compile(r"ops-(?:source-([0-9a-f]{20})|check-([0-9a-f]{20})-(?:baseline|verification)):latest")
CLUSTER_REFERENCE = re.compile(r"sha256:[0-9a-f]{64}|ops-(?:source|check)-[0-9a-f]{20}[a-z-]*")
BUILD_ACTIONS = {"build", "buildx", "bake", "pull", "push", "load", "save", "import", "commit", "tag", "up"}


def command(*args: str, timeout: int = 60) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{' '.join(args[:6])}: {result.stderr.strip()[:300]}")
    return result.stdout


def inspect_images(ids: list[str]) -> dict[str, dict]:
    images = {}
    for start in range(0, len(ids), 200):
        for item in json.loads(command(*DOCKER, "image", "inspect", *ids[start:start + 200])):
            images[item["Id"]] = item
    return images


def all_images() -> dict[str, dict]:
    return inspect_images(sorted(set(command(*DOCKER, "image", "ls", "-aq", "--no-trunc").split())))


def container_images() -> set[str]:
    ids = command(*DOCKER, "container", "ls", "-aq", "--no-trunc").split()
    return set(command(*DOCKER, "container", "inspect", "--format", "{{.Image}}", *ids).split()) if ids else set()


def cluster_images() -> set[str]:
    """IDs and check image names in workloads, retained rollback revisions, or on either k3d node."""
    found = set(CLUSTER_REFERENCE.findall(command(*KUBECTL, "get", WORKLOADS, "-A", "-o", "json", timeout=90)))
    for role in ("server", "agent"):
        nodes = command(*DOCKER, "container", "ls", "-a", "--filter", "label=app=k3d", "--filter",
                        f"label=k3d.role={role}", "--format", "{{.Names}}").split()
        if not nodes:
            raise RuntimeError(f"no k3d {role} node found")
        for node in nodes:
            found |= set(CLUSTER_REFERENCE.findall(command(*DOCKER, "exec", node, "crictl", "images", "-o", "json")))
    return found


def build_running() -> bool:
    if command("systemctl", "--user", "list-units", RELEASE_UNITS, "--state=active,activating,deactivating",
               "--no-legend", "--plain").strip():
        return True
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            argv = path.read_bytes().decode(errors="replace").split("\0")
        except (FileNotFoundError, ProcessLookupError):
            continue
        name = Path(argv[0]).name
        if name.startswith("docker") and BUILD_ACTIONS & set(argv[1:]) or name == "k3d" and "image" in argv[1:]:
            return True
    return False


def named_at(image: dict) -> datetime | None:
    """Last time the image was tagged; None for build steps that never had a name."""
    value = (image.get("Metadata") or {}).get("LastTagTime") or "0001"
    return None if value.startswith("0001") else datetime.fromisoformat(value)


def release_repo() -> Path:
    """Repository release builds fetch their source from, as configured on the live release service."""
    match = re.search(r"\bINVESTMENT_CODE_REPO=(\S+)",
                      command("systemctl", "--user", "show", RELEASE_SERVICE, "--property=Environment"))
    if not match or not Path(match[1]).is_dir():
        raise RuntimeError("release source repository not found")
    return Path(match[1])


def source_exists(repo: Path, commit: str) -> bool:
    return subprocess.run(("git", "-C", str(repo), "cat-file", "-e", commit + "^{commit}"),
                          capture_output=True, timeout=30).returncode == 0


def build_failed(identity: str, root: Path) -> bool:
    """Every recorded attempt must have failed; a missing receipt can mean a build is still running."""
    attempts = list((root / identity).glob("*/*"))
    try:
        return bool(attempts) and all(
            json.loads((attempt / "result.json").read_text())["state"] == "failed" for attempt in attempts)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def keep_reason(image: dict, protected: set[str], root: Path, repo: Path, now: datetime) -> str | None:
    tags = image.get("RepoTags") or []
    matches = [CHECK_TAG.fullmatch(tag) for tag in tags]
    if image["Id"] in protected or any(tag.split(":")[0] in protected for tag in tags):
        return "container_or_cluster"
    if not tags or image.get("RepoDigests") or not all(matches):
        return "not_release_check"
    identities = [match[1] or match[2] for match in matches]
    if not all(build_failed(identity, root) for identity in identities):
        return "build_not_failed"
    if not all(source_exists(repo, path.name) for identity in identities for path in (root / identity).iterdir()):
        return "source_unavailable"
    tagged = named_at(image)
    if tagged is None or now - tagged < MIN_AGE:
        return "recent"
    return None


def plan(images: dict[str, dict], protected: set[str], root: Path, repo: Path,
         now: datetime) -> tuple[list[dict], Counter]:
    """Order removals child first, including the unnamed build steps Docker removes with each image."""
    children = defaultdict(set)
    for image in images.values():
        if image.get("Parent"):
            children[image["Parent"]].add(image["Id"])
    gone: set[str] = set()
    removals, kept = [], Counter()
    for image in sorted(images.values(), key=lambda item: item["Created"], reverse=True):
        if not image.get("RepoTags") and not image.get("RepoDigests") and children[image["Id"]]:
            continue
        reason = keep_reason(image, protected, root, repo, now)
        if reason is None and children[image["Id"]] - gone:
            reason = "has_children"
        steps = {image["Id"]}
        parent = images.get(image.get("Parent") or "")
        while reason is None and parent and not parent.get("RepoTags") and not parent.get("RepoDigests"):
            if parent["Id"] in protected or named_at(parent):
                reason = "protected_parent"
            elif children[parent["Id"]] - gone - steps:
                break
            else:
                steps.add(parent["Id"])
                parent = images.get(parent.get("Parent") or "")
        if reason:
            kept[reason] += 1
            continue
        gone |= steps
        removals.append({"id": image["Id"], "tags": sorted(image["RepoTags"]), "tagged_at": image["Metadata"]["LastTagTime"],
                         "estimated_mb": round((image["Size"] - (parent["Size"] if parent else 0)) / 1e6, 1)})
    return removals, kept


def unchanged(item: dict, tags: list[str], root: Path, repo: Path) -> bool:
    image = inspect_images([item["id"]])[item["id"]]
    return (sorted(image.get("RepoTags") or []) == tags and not image.get("RepoDigests")
            and image["Metadata"]["LastTagTime"] == item["tagged_at"]
            and keep_reason(image, container_images() | cluster_images(), root, repo, datetime.now(timezone.utc)) is None)


def remove(removals: list[dict], root: Path, repo: Path, report: dict) -> None:
    for item in removals:
        for number, tag in enumerate(item["tags"]):
            if not unchanged(item, item["tags"][number:], root, repo) or build_running():
                report["deferred"] = True
                return
            # Never forced: Docker itself refuses if a container appeared meanwhile.
            command(*DOCKER, "image", "rm", tag, timeout=120)
            report["removed_tags"].append(tag)


def image_usage() -> str:
    rows = [json.loads(line) for line in command(*DOCKER, "system", "df", "--format", "{{json .}}", timeout=180).splitlines()]
    return next(row["Size"] for row in rows if row["Type"] == "Images")


def run(apply: bool, root: Path) -> dict:
    report = {"mode": "apply" if apply else "dry-run", "deferred": False, "removed_tags": []}
    if build_running():
        return {**report, "deferred": True}
    repo, images = release_repo(), all_images()
    removals, kept = plan(images, container_images() | cluster_images(), root, repo, datetime.now(timezone.utc))
    report.update(candidates=removals, kept=dict(kept), usage_before=image_usage())
    if not apply:
        return report
    try:
        remove(removals, root, repo, report)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        report["error"] = str(exc)
    report["usage_after"] = image_usage()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="remove the candidates instead of only listing them")
    report = run(parser.parse_args().apply, RECEIPTS)
    print(json.dumps(report))
    return 1 if "error" in report else 0


if __name__ == "__main__":
    sys.exit(main())
