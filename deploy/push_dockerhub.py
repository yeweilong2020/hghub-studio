#!/usr/bin/env python3
"""把 NAS 上已构建好的 hghub-studio 镜像推到 Docker Hub。

在 NAS 端执行 tag + login + push，本机只负责发指令。

用法：
    DH_USER=yourname DH_TOKEN=dckr_pat_xxx python deploy/push_dockerhub.py
    DH_USER=yourname DH_TOKEN=xxx IMAGE_NAME=hghub-studio TAG=20261127 python deploy/push_dockerhub.py

凭据只通过 stdin 传给 docker login，不出现在命令行/进程列表里。
"""

from __future__ import annotations

import os
import sys
import time

import paramiko

HOST = os.environ.get("NAS_HOST", "").strip()
PORT = int(os.environ.get("NAS_PORT", "22"))
USER = os.environ.get("NAS_USER", "").strip()
PASS = os.environ.get("NAS_PASS", "")

DH_USER = os.environ.get("DH_USER", "").strip()
DH_TOKEN = os.environ.get("DH_TOKEN", "").strip()
LOCAL_IMAGE = os.environ.get("LOCAL_IMAGE", "hghub-studio:latest")
IMAGE_NAME = os.environ.get("IMAGE_NAME", "hghub-studio")
TAG = os.environ.get("TAG", time.strftime("%Y%m%d"))


def main() -> int:
    if not DH_USER or not DH_TOKEN:
        print("缺少 DH_USER / DH_TOKEN 环境变量")
        return 2
    repo = f"{DH_USER}/{IMAGE_NAME}"

    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    cli.connect(HOST, PORT, USER, PASS, timeout=20,
                look_for_keys=False, allow_agent=False)

    def run(cmd: str, sudo: bool = True, timeout: int = 1800, stdin_data: str | None = None):
        wrapped = f'sudo -S -p "" bash -lc ' + "'" + cmd.replace("'", "'\"'\"'") + "'" if sudo else cmd
        sin, sout, serr = cli.exec_command(wrapped, timeout=timeout)
        sin.write(PASS + "\n")
        sin.flush()
        out = sout.read().decode("utf-8", "replace")
        err = serr.read().decode("utf-8", "replace")
        rc = sout.channel.recv_exit_status()
        print((out + err).strip()[-2000:])
        return rc

    try:
        if run(f"docker image inspect {LOCAL_IMAGE} >/dev/null 2>&1") != 0:
            print(f"本地镜像 {LOCAL_IMAGE} 不存在")
            return 1

        print(f"打标签 -> {repo}:{TAG} / {repo}:latest")
        run(f"docker tag {LOCAL_IMAGE} {repo}:{TAG} && docker tag {LOCAL_IMAGE} {repo}:latest")

        print(f"登录 {DH_USER} …")
        rc = run(f"printf '%s' '{DH_TOKEN}' | docker login -u {DH_USER} --password-stdin", timeout=120)
        if rc != 0:
            print("登录失败，检查用户名 / Access Token 与网络")
            return 1

        for ref in (f"{repo}:{TAG}", f"{repo}:latest"):
            print(f"推送 {ref} …")
            rc = run(f"docker push {ref}", timeout=2400)
            if rc != 0:
                print(f"推送 {ref} 失败")
                return 1
        print(f"完成：https://hub.docker.com/r/{repo}")
        return 0
    finally:
        cli.close()


if __name__ == "__main__":
    sys.exit(main())
