"""Alert before the shared WSL root reaches the kubelet eviction threshold; never deletes anything."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.request

GIB = 1024**3
ROOT = "/"
# Both k3d nodes evict pods below 5% (about 20GiB) free on this filesystem.
WARNING_FREE = 40 * GIB
CRITICAL_FREE = 28 * GIB
RECOVERY_MARGIN = 5 * GIB
WARNING_INODES = 0.85
CRITICAL_INODES = 0.93
INODE_RECOVERY_MARGIN = 0.02
REMINDER_SECONDS = 6 * 3600
LEVELS = ("ok", "warning", "critical")
KUBECTL = "/usr/local/bin/kubectl"
CONTEXT = "k3d-dev-cluster"


def usage(path: str = ROOT) -> dict:
    stats = os.statvfs(path)
    return {"free": stats.f_bavail * stats.f_frsize, "total": stats.f_blocks * stats.f_frsize,
            "inode_ratio": 1 - stats.f_favail / stats.f_files if stats.f_files else 0.0}


def rank(state: dict, free_margin: int = 0, inode_margin: float = 0.0) -> int:
    if state["free"] < CRITICAL_FREE + free_margin or state["inode_ratio"] > CRITICAL_INODES - inode_margin:
        return 2
    if state["free"] < WARNING_FREE + free_margin or state["inode_ratio"] > WARNING_INODES - inode_margin:
        return 1
    return 0


def next_level(state: dict, previous: int) -> int:
    """Rise immediately; fall only after clearing the threshold by the recovery margin."""
    return max(rank(state), min(previous, rank(state, RECOVERY_MARGIN, INODE_RECOVERY_MARGIN)))


def message(state: dict, level: int) -> str:
    label = "긴급" if level == 2 else "주의"
    return (f"[디스크 여유 {label}] WSL 공용 디스크 여유 {state['free'] / GIB:.1f}GiB "
            f"/ 전체 {state['total'] / GIB:.0f}GiB, inode 사용 {state['inode_ratio']:.0%}. "
            f"여유가 약 {state['total'] * 0.05 / GIB:.0f}GiB 아래로 내려가면 토스 워커를 포함한 파드가 퇴출될 수 있습니다. "
            "자동 삭제는 하지 않았습니다. Postgres 임시 파일은 `kubectl logs tradingview-postgres-0`의 "
            "`temporary file` 기록에서 확인하세요.")


def webhook() -> str:
    result = subprocess.run(
        [KUBECTL, "--context", CONTEXT, "--request-timeout=10s", "-n", "default", "get", "secret",
         "slack-configs", "-o", "jsonpath={.data.GITHUB_NOTI_WEBHOOK}"],
        capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RuntimeError("notification secret unavailable")
    url = base64.b64decode(result.stdout.strip(), validate=True).decode()
    if not re.fullmatch(r"https://hooks\.slack\.com/services/[A-Za-z0-9_/-]+", url):
        raise RuntimeError("notification secret has an unexpected shape")
    return url


def notify(text: str) -> None:
    request = urllib.request.Request(webhook(), data=json.dumps({"text": text}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=10) as response:
        if response.status != 200 or response.read(100).strip() != b"ok":
            raise RuntimeError("notification rejected")


def load(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        return {"level": LEVELS.index(value["level"]), "notified_at": float(value["notified_at"])}
    except (OSError, ValueError, KeyError, TypeError):
        return {"level": 0, "notified_at": 0.0}


def save(path: Path, level: int, notified_at: float) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"level": LEVELS[level], "notified_at": notified_at}))
    temporary.replace(path)


def run(state_path: Path, now: float) -> int:
    state = usage()
    previous = load(state_path)
    level = next_level(state, previous["level"])
    notified_at = previous["notified_at"]
    due = level > previous["level"] or (level and not 0 <= now - notified_at < REMINDER_SECONDS)
    report = {"level": LEVELS[level], "free_gib": round(state["free"] / GIB, 1),
              "inode_ratio": round(state["inode_ratio"], 3), "alerted": False}
    if due:
        # Prove the state is writable first; otherwise every tick would resend the same alert.
        save(state_path, previous["level"], notified_at)
        try:
            notify(message(state, level))
        except Exception as exc:
            # The level is not saved, so the next tick retries; exception text could hold the webhook.
            print(json.dumps({**report, "error": type(exc).__name__}))
            return 1
        notified_at = now
        report["alerted"] = True
    save(state_path, level, notified_at)
    if level or previous["level"]:
        print(json.dumps(report))
    return 0


def main() -> int:
    # systemd keeps this on tmpfs, so a full root disk cannot lose the state and repeat alerts.
    return run(Path(os.environ["RUNTIME_DIRECTORY"]) / "state.json", time.time())


if __name__ == "__main__":
    sys.exit(main())
