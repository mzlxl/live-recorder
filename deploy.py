#!/usr/bin/env python3
"""一键部署：本地提交 → 变基拉取 → 推送 → SSH tc 拉取并重新部署。

用法：
    python deploy.py                     # 交互输入提交说明
    python deploy.py -m "修复录制状态"    # 直接指定提交说明
    python deploy.py --dry-run           # 只打印将执行的命令，不改动任何东西

默认在本地通过 SSH 别名 tc 连接 ~/live-recorder-system；若识别到脚本已在
服务器上，则直接在当前目录拉取并重新部署，不做提交/推送、也不调用 ssh。
识别依次看：脚本所在目录是否为部署目录、ssh tc 返回的主机名是否与本机一致、
当前目录是否正运行 recorder 容器。可用 --on-server / --local 强制指定模式。

拉取后执行 docker compose up -d --build --wait，可用 --deploy-command 换成
服务器上的其他重新部署命令。脚本不保存任何 IP 或密钥，只用 ssh tc 别名。
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_HOST = "tc"
DEFAULT_DIR = "~/live-recorder-system"
DEFAULT_DEPLOY_CMD = "docker compose up -d --build --wait"
DEFAULT_HEALTH_URL = "http://127.0.0.1:8888/healthz"
DEFAULT_LOGS_CMD = "docker compose logs --tail 50 recorder"

_dry_run = False


class DeployError(RuntimeError):
    pass


def display(cmd: list[str]) -> str:
    parts = [str(part) for part in cmd]
    if parts[0] == "ssh" and len(parts) >= 4:
        return f"ssh {parts[-2]} {shlex.quote(parts[-1])}"
    return shlex.join(parts)


def run(cmd: list[str], *, capture: bool = False, check: bool = True, mutating: bool = False) -> str:
    print(f"$ {display(cmd)}", flush=True)
    if _dry_run and mutating:
        print("  [dry-run] 跳过", flush=True)
        return "" if capture else None
    try:
        proc = subprocess.run(
            [str(part) for part in cmd],
            cwd=ROOT,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=capture,
            check=check,
        )
    except FileNotFoundError as exc:
        raise DeployError(f"找不到命令：{cmd[0]}") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip() if capture else ""
        if detail:
            print(detail, file=sys.stderr)
        raise DeployError(f"命令失败（退出码 {exc.returncode}）：{display(cmd)}") from exc
    return (proc.stdout or "").strip() if capture else None


def ssh_cmd(host: str, script: str) -> list[str]:
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, script]


def sh_cmd(script: str) -> list[str]:
    return ["sh", "-c", script]


def quote_remote_path(path: str) -> str:
    # 保留 ~ 不被引号包住，否则服务器 shell 不会展开家目录。
    if path == "~":
        return "~"
    if path.startswith("~/"):
        return "~/" + shlex.quote(path[2:])
    return shlex.quote(path)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-m", "--message", help="提交说明；不传则交互输入，回车使用时间戳")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--on-server", action="store_true", help="强制服务器模式：只在当前目录拉取并重新部署")
    mode.add_argument("--local", action="store_true", help="强制本地模式：即使当前目录看起来是部署目录")
    parser.add_argument("--host", default=os.environ.get("RECORDER_DEPLOY_HOST", DEFAULT_HOST), help="SSH 主机或别名（默认 tc）")
    parser.add_argument("--remote-dir", default=os.environ.get("RECORDER_DEPLOY_DIR", DEFAULT_DIR), help="服务器部署目录")
    parser.add_argument("--remote-branch", default=os.environ.get("RECORDER_DEPLOY_BRANCH", ""), help="服务器当前分支，默认与本地一致")
    parser.add_argument("--deploy-command", default=os.environ.get("RECORDER_DEPLOY_CMD", DEFAULT_DEPLOY_CMD), help="git pull 后在服务器执行的重新部署命令")
    parser.add_argument("--health-url", default=os.environ.get("RECORDER_HEALTH_URL", DEFAULT_HEALTH_URL), help="部署后的健康检查地址")
    parser.add_argument("--skip-health", action="store_true", help="跳过健康检查")
    parser.add_argument("--logs-command", default=os.environ.get("RECORDER_LOGS_CMD", DEFAULT_LOGS_CMD), help="部署后打印的日志命令")
    parser.add_argument("--skip-logs", action="store_true", help="不打印日志")
    parser.add_argument("--dry-run", action="store_true", help="只打印命令，不执行会改动的操作")
    return parser.parse_args(argv)


def detect_mode(args: argparse.Namespace) -> str:
    if args.on_server:
        return "server"
    if args.local:
        return "local"

    # 1. 脚本就在部署目录里：最直接的信号。
    try:
        if ROOT.resolve() == Path(args.remote_dir).expanduser().resolve():
            return "server"
    except OSError:
        pass

    # 2. 通过 ssh 别名对比主机名：能连上且主机名不同，说明是本地开发机。
    #    连不上时继续用下面的本地线索判断，不依赖任何 IP 或密钥。
    if shutil.which("ssh"):
        remote_host = run(ssh_cmd(args.host, "hostname"), capture=True, check=False)
        if remote_host:
            return "server" if remote_host == socket.gethostname() else "local"

    # 3. ssh 不通时，看当前目录是否正跑着 recorder 容器。
    if shutil.which("docker"):
        services = run(["docker", "compose", "ps", "--status", "running", "--format", "{{.Service}}"], cwd=ROOT, capture=True, check=False)
        if "recorder" in services.splitlines():
            return "server"

    return "local"


def main(argv: list[str] | None = None) -> None:
    global _dry_run
    args = parse_args(argv)
    _dry_run = args.dry_run

    if not shutil.which("git"):
        raise DeployError("需要 git 在 PATH 中")

    mode = detect_mode(args)
    label = "服务器（直接在当前目录重新部署）" if mode == "server" else "本地（提交推送后通过 ssh tc 远程部署）"
    print(f"运行模式：{label}", flush=True)

    if run(["git", "rev-parse", "--is-inside-work-tree"], capture=True, check=False) != "true":
        raise DeployError(f"{ROOT} 不是 Git 工作区")
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], capture=True)
    if branch in ("", "HEAD"):
        raise DeployError("当前处于 detached HEAD，请先切回分支")
    run(["git", "remote", "get-url", "origin"], capture=True)

    qdir = quote_remote_path(str(ROOT) if mode == "server" else args.remote_dir)

    def remote(script: str, **kwargs):
        cmd = sh_cmd(script) if mode == "server" else ssh_cmd(args.host, script)
        return run(cmd, **kwargs)

    if mode == "server":
        print("\n[1/3] 预检服务器工作区", flush=True)
        status = run(["git", "status", "--short"], capture=True)
        if status:
            raise DeployError("服务器工作区有未提交改动，请先处理：\n" + status)
        if args.remote_branch and args.remote_branch != branch:
            raise DeployError(f"当前分支为 {branch}，与 --remote-branch {args.remote_branch} 不一致")
    else:
        if not shutil.which("ssh"):
            raise DeployError("需要 ssh 在 PATH 中")
        print("\n[1/5] 预检本地仓库与服务器", flush=True)
        run(ssh_cmd(args.host, "true"))
        remote_branch = run(ssh_cmd(args.host, f"git -C {quote_remote_path(args.remote_dir)} rev-parse --abbrev-ref HEAD"), capture=True, check=False)
        expected = args.remote_branch or branch
        if not remote_branch:
            raise DeployError(f"服务器目录 {args.remote_dir} 不存在或不是 Git 仓库")
        if remote_branch != expected:
            raise DeployError(f"服务器分支为 {remote_branch}，本地为 {expected}；请用 --remote-branch 明确指定")

        print("\n[2/5] 提交本地改动", flush=True)
        status = run(["git", "status", "--short"], capture=True)
        if status:
            print("待提交改动：")
            print(status)
            default_msg = f"deploy: {dt.datetime.now():%Y-%m-%d %H:%M:%S}"
            if args.message is not None:
                message = args.message.strip() or default_msg
            elif _dry_run or not sys.stdin.isatty():
                message = default_msg
                print(f"非交互环境，使用默认提交说明：{message}")
            else:
                try:
                    entered = input(f"提交说明（回车使用「{default_msg}」）：").strip()
                except EOFError:
                    entered = ""
                message = entered or default_msg
            run(["git", "add", "-A"], mutating=True)
            run(["git", "commit", "-m", message], mutating=True)
        else:
            print("无本地改动，跳过提交。")

        print("\n[3/5] 变基拉取并推送", flush=True)
        try:
            run(["git", "pull", "--rebase", "origin", branch], mutating=True)
        except DeployError:
            print("变基冲突：解决后执行 git rebase --continue，或执行 git rebase --abort 放弃；处理完再重跑本脚本。", file=sys.stderr)
            raise
        run(["git", "push", "origin", branch], mutating=True)

    print("\n[2/3] 拉取并重新部署" if mode == "server" else "\n[4/5] 服务器拉取并重新部署", flush=True)
    deploy_script = f"set -e; cd {qdir}; git pull --ff-only; {args.deploy_command}"
    remote(deploy_script, mutating=True)

    print("\n[3/3] 验证与日志" if mode == "server" else "\n[5/5] 验证与日志", flush=True)
    if _dry_run:
        print("[dry-run] 跳过健康检查与日志。")
    else:
        if args.skip_health:
            print("已跳过健康检查。")
        else:
            health = remote(f"curl -fsS --max-time 5 {shlex.quote(args.health_url)} >/dev/null && echo OK", capture=True, check=False)
            if health != "OK":
                raise DeployError(f"健康检查未通过：{args.health_url}；可用 --health-url 指定实际端口，或 --skip-health 跳过")
            print("健康检查通过。")
        if not args.skip_logs:
            remote(f"cd {qdir}; {args.logs_command}", check=False)

    if _dry_run:
        print("\ndry-run 结束：仅打印命令，未做任何改动。", flush=True)
    else:
        target = str(ROOT) if mode == "server" else f"{args.host}:{args.remote_dir}"
        print(f"\n部署完成：{target}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except DeployError as exc:
        print(f"\n部署失败：{exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n已取消", file=sys.stderr)
        sys.exit(130)
