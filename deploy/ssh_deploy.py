#!/usr/bin/env python3
"""通过 SSH/SFTP 部署 hghub-studio 到飞牛 NAS。

用法（在工程根目录执行）：
    .venv/Scripts/python.exe deploy/ssh_deploy.py upload    # 仅上传改动文件
    .venv/Scripts/python.exe deploy/ssh_deploy.py build     # 重建并重启容器
    .venv/Scripts/python.exe deploy/ssh_deploy.py verify    # 健康检查 + 接口自检
    .venv/Scripts/python.exe deploy/ssh_deploy.py all       # 上传 + 构建 + 验证

凭据可用环境变量覆盖：NAS_HOST / NAS_PORT / NAS_USER / NAS_PASS / NAS_DIR
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import sys
import time

import paramiko

HOST = os.environ.get("NAS_HOST", "").strip()
PORT = int(os.environ.get("NAS_PORT", "22"))
USER = os.environ.get("NAS_USER", "").strip()
PASS = os.environ.get("NAS_PASS", "")
REMOTE = os.environ.get("NAS_DIR", "").strip()

MISSING = [name for name, value in (
    ("NAS_HOST", HOST), ("NAS_USER", USER), ("NAS_PASS", PASS), ("NAS_DIR", REMOTE)
) if not value]
if MISSING:
    raise SystemExit(
        "缺少环境变量：" + ", ".join(MISSING) + "\n"
        "示例：NAS_HOST=192.168.1.10 NAS_USER=admin NAS_PASS=yourpass "
        "NAS_DIR=/vol1/1000/docker/hghub-studio python deploy/ssh_deploy.py upload"
    )

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 相对工程根的路径。注意：docker-compose.yml 不上传！
# NAS 上那份是本机专用版（8321:8080、/vol1/1000 挂载），工程根这份是通用模板，
# 覆盖会把端口打回 8080 并与 qbittorrent 冲突。
FILES = [
    "app.py",
    "batch.py",
    "settings.py",
    "hls.py",
    "tasks.py",
    "library.py",
    "aes.py",
    "logs.py",
    "progress.py",
    "auto.py",
    "catalog_cache.py",
    "enrich.py",
    "requirements.txt",
    "Dockerfile",
]

# templates / static / sources 整包递归上传：新增静态资源（如 static/vendor/hls.min.js）
# 不会再因为忘记加进清单而导致镜像里缺文件。
for _dir in ("templates", "static", "sources"):
    _base = os.path.join(ROOT, _dir)
    for _root, _dirs, _names in os.walk(_base):
        _dirs[:] = [d for d in _dirs if d != "__pycache__"]
        for _name in sorted(_names):
            _abs = os.path.join(_root, _name)
            FILES.append(os.path.relpath(_abs, ROOT).replace(os.sep, "/"))


def connect() -> paramiko.SSHClient:
    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    cli.connect(HOST, PORT, USER, PASS, timeout=20,
                look_for_keys=False, allow_agent=False)
    return cli


def run(cli, cmd: str, sudo: bool = False, quiet: bool = False,
        timeout: int = 3600) -> tuple[int, str]:
    """执行远端命令；sudo 时密码走 stdin，不出现在命令行里。"""
    wrapped = f'sudo -S -p "" bash -lc {shquote(cmd)}' if sudo else f'bash -lc {shquote(cmd)}'
    stdin, stdout, stderr = cli.exec_command(wrapped, timeout=timeout, get_pty=False)
    if sudo:
        stdin.write(PASS + "\n")
        stdin.flush()
    try:
        stdin.channel.shutdown_write()
    except Exception:
        pass
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    rc = stdout.channel.recv_exit_status()
    if not quiet:
        text = (out + err).rstrip()
        if text:
            print(text)
    return rc, out + err


def shquote(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


def sha256_local(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def stage_upload(cli) -> int:
    sftp = cli.open_sftp()
    tmp = posixpath.join(REMOTE, ".deploy_tmp")
    try:
        sftp.stat(tmp)
    except IOError:
        sftp.mkdir(tmp)

    print(f"上传 {len(FILES)} 个文件到 {tmp} ...")
    uploaded: list[str] = []
    for rel in FILES:
        local = os.path.join(ROOT, rel.replace("/", os.sep))
        if not os.path.exists(local):
            print(f"  [跳过] 本地缺失 {rel}")
            continue
        remote_dir = posixpath.dirname(posixpath.join(tmp, rel))
        # 逐级建目录
        parts = remote_dir.split("/")
        for i in range(1, len(parts) + 1):
            d = "/".join(parts[:i])
            if not d:
                continue
            try:
                sftp.stat(d)
            except IOError:
                sftp.mkdir(d)
        sftp.put(local, posixpath.join(tmp, rel))
        size = os.path.getsize(local)
        print(f"  ✓ {rel}  ({size} B)")
        uploaded.append(rel)
    sftp.close()

    # 备份旧文件后用 sudo 覆盖（原文件属主 wl，但权限为 0，需 root 写入）
    ts = time.strftime("%Y%m%d-%H%M%S")
    backup = posixpath.join(REMOTE, f".backup-{ts}")
    hash_targets = " ".join(uploaded)
    py_files = " ".join(f"{REMOTE}/{rel}" for rel in uploaded if rel.endswith(".py"))
    cmds = [
        f"mkdir -p {backup}",
        f"cp -a {REMOTE}/app.py {REMOTE}/settings.py {REMOTE}/hls.py {REMOTE}/tasks.py "
        f"{REMOTE}/library.py {REMOTE}/templates {REMOTE}/static {backup}/ 2>/dev/null || true",
        f"cp -a {tmp}/. {REMOTE}/",
        f"chown -R {USER}:root {REMOTE}/app.py {REMOTE}/templates {REMOTE}/static "
        f"{REMOTE}/Dockerfile {REMOTE}/requirements.txt {py_files} 2>/dev/null || true",
        f"chmod 644 {REMOTE}/Dockerfile {REMOTE}/requirements.txt {py_files}",
        f"chmod -R a+r {REMOTE}/templates {REMOTE}/static",
        f"rm -rf {tmp}",
        f"cd {REMOTE} && sha256sum {hash_targets}",
    ]
    print("落盘 + 备份到", backup)
    rc, out = run(cli, " && ".join(cmds), sudo=True)
    if rc != 0:
        print("！落盘命令返回非 0，请检查上面输出")
        return 1

    # 校验哈希
    remote_hash = {}
    for line in out.strip().splitlines():
        if "  " in line:
            hv, _, path = line.partition("  ")
            remote_hash[path.strip()] = hv.strip()
    bad = []
    for rel in uploaded:
        lh = sha256_local(os.path.join(ROOT, rel.replace("/", os.sep)))
        rh = remote_hash.get(rel)
        if rh != lh:
            bad.append((rel, lh[:12], (rh or "缺失")[:12]))
    if bad:
        print("！哈希不一致：")
        for rel, a, b in bad:
            print(f"   {rel}: local={a} remote={b}")
        return 1
    print(f"哈希校验通过：{len(uploaded)} 个文件一致")
    return 0


def stage_build(cli) -> int:
    print("重建镜像并重启容器（首次可能较久）...")
    rc, _ = run(
        cli,
        f"cd {REMOTE} && set -o pipefail && docker compose up -d --build 2>&1 | tail -50",
        sudo=True,
        timeout=1800,
    )
    if rc != 0:
        print("！构建/启动失败")
        return rc
    # 等健康
    for i in range(40):
        rc2, out2 = run(cli, "docker inspect -f '{{.State.Health.Status}}' hghub-studio", sudo=True, quiet=True)
        status = out2.strip()
        if status == "healthy":
            print(f"容器 healthy（等待 {i * 5}s）")
            return 0
        if status in ("unhealthy",):
            print("！容器 unhealthy，打印最近日志：")
            run(cli, "docker logs --tail 60 hghub-studio 2>&1", sudo=True)
            return 1
        time.sleep(5)
    print("！等待健康超时，打印最近日志：")
    run(cli, "docker logs --tail 60 hghub-studio 2>&1", sudo=True)
    return 1


def stage_verify(cli) -> int:
    checks = [
        ("容器状态", "docker ps --filter name=hghub-studio --format '{{.Status}} {{.Ports}}'"),
        ("健康接口", "curl -fsS http://127.0.0.1:8321/healthz"),
        ("设置接口", "curl -fsS http://127.0.0.1:8321/api/settings | head -c 400"),
        ("日志接口", "curl -fsS 'http://127.0.0.1:8321/api/logs?limit=3' | head -c 300"),
        ("页面版本", "curl -fsS http://127.0.0.1:8321/ | grep -o 'app.js?v=[0-9.]*' | head -2"),
    ]
    ok = True
    for name, cmd in checks:
        rc, out = run(cli, cmd, sudo=(name == "容器状态"), quiet=True)
        print(f"[{name}] rc={rc} {out.strip()[:300]}")
        if rc != 0:
            ok = False
    return 0 if ok else 1


def stage_image(cli) -> int:
    """只构建镜像，不动正在跑的容器（推 Hub 前用）。"""
    print("构建镜像 hghub-studio:latest ...")
    rc, out = run(
        cli,
        f"cd {REMOTE} && docker build -t hghub-studio:latest . 2>&1 | tail -25",
        sudo=True,
        timeout=2400,
    )
    if rc != 0:
        print("！构建失败")
        return rc
    rc2, out2 = run(cli, "docker images hghub-studio:latest --format '{{.Repository}}:{{.Tag}} {{.Size}} {{.CreatedSince}}'", sudo=True, quiet=True)
    print("镜像就绪：", out2.strip())
    return 0 if rc2 == 0 else rc2


def main() -> int:
    stage = sys.argv[1] if len(sys.argv) > 1 else "all"
    cli = connect()
    print(f"已连接 {USER}@{HOST}:{PORT}  目录 {REMOTE}")
    try:
        if stage in ("upload", "all"):
            rc = stage_upload(cli)
            if rc:
                return rc
        if stage in ("build", "all"):
            rc = stage_build(cli)
            if rc:
                return rc
        if stage == "image":
            return stage_image(cli)
        if stage in ("verify", "all"):
            rc = stage_verify(cli)
            if rc:
                return rc
    finally:
        cli.close()
    print("完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
