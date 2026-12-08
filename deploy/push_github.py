#!/usr/bin/env python3
"""通过 GitHub Git Data API 把当前 Git 提交内容推到远端仓库。

适用场景：本机 git 协议（git-upload-pack / git-receive-pack）被网络策略阻断，
但 https://api.github.com 可访问。

用法：
    GITHUB_TOKEN=ghp_xxx GH_REPO=owner/repo python deploy/push_github.py

可选环境变量：
    GH_REPO     默认 yeweilong2020/hghub-studio
    GH_BRANCH   默认 main
    GITHUB_TOKEN  必填，需要 repo 权限（classic）或 Contents: write（fine-grained）

脚本以「当前工作区的 git ls-files 结果」为准逐个上传 blob，因此**不做** .gitignore
之外的过滤；提交信息取本地 HEAD 的提交说明。空仓库首次推送会先用 Contents API
落一个 README 作为初始提交（GitHub 不允许在空仓库上直接建 blob）。
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

REPO = os.environ.get("GH_REPO", "yeweilong2020/hghub-studio").strip()
BRANCH = os.environ.get("GH_BRANCH", "main").strip()
TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
API = "https://api.github.com"

if not TOKEN:
    raise SystemExit("缺少 GITHUB_TOKEN 环境变量（repo 权限）")


def call(method: str, path: str, payload=None, tries: int = 4):
    body = json.dumps(payload).encode() if payload is not None else None
    for attempt in range(1, tries + 1):
        req = urllib.request.Request(
            API + path,
            data=body,
            method=method,
            headers={
                "Authorization": "Bearer " + TOKEN,
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "User-Agent": "hghub-pusher",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            if attempt == tries:
                raise SystemExit(f"{method} {path} -> {exc.code} {detail}") from exc
            time.sleep(2 * attempt)
        except Exception as exc:  # noqa: BLE001
            if attempt == tries:
                raise SystemExit(f"{method} {path} -> {exc}") from exc
            time.sleep(2 * attempt)
    raise AssertionError("unreachable")


def main() -> int:
    cwd = os.getcwd()
    files = [f for f in subprocess.check_output(["git", "ls-files"], text=True).splitlines() if f]
    print(f"仓库 {REPO}，分支 {BRANCH}，文件 {len(files)} 个")

    try:
        head = call("GET", f"/repos/{REPO}/git/ref/heads/{BRANCH}")
        base_commit = head["object"]["sha"]
        print("已有分支，父提交", base_commit[:8])
    except SystemExit:
        print("空仓库，先用 README 打底")
        with open(os.path.join(cwd, "README.md"), "rb") as fh:
            seeded = call(
                "PUT",
                f"/repos/{REPO}/contents/README.md",
                {
                    "message": "chore: seed repository",
                    "content": base64.b64encode(fh.read()).decode(),
                    "branch": BRANCH,
                },
            )
        base_commit = seeded["commit"]["sha"]
        print("初始提交", base_commit[:8])

    tree = []
    for i, rel in enumerate(files, 1):
        with open(os.path.join(cwd, rel), "rb") as fh:
            blob = call(
                "POST",
                f"/repos/{REPO}/git/blobs",
                {"content": base64.b64encode(fh.read()).decode(), "encoding": "base64"},
            )
        tree.append({"path": rel, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        print(f"  [{i}/{len(files)}] {rel}  {blob['sha'][:8]}")

    msg = subprocess.check_output(["git", "log", "-1", "--pretty=%B"], text=True).strip()
    base_tree = call("GET", f"/repos/{REPO}/git/commits/{base_commit}")["tree"]["sha"]
    new_tree = call("POST", f"/repos/{REPO}/git/trees", {"tree": tree, "base_tree": base_tree})
    print("tree", new_tree["sha"][:8])

    commit = call(
        "POST",
        f"/repos/{REPO}/git/commits",
        {"message": msg, "tree": new_tree["sha"], "parents": [base_commit]},
    )
    print("commit", commit["sha"][:8])

    call("PATCH", f"/repos/{REPO}/git/refs/heads/{BRANCH}", {"sha": commit["sha"], "force": True})
    print("PUSHED", commit["sha"])
    print(f"https://github.com/{REPO}/commit/{commit['sha']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
