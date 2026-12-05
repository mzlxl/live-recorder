#!/usr/bin/env python3
"""一键部署：本地提交 → 变基拉取 → 推送 → SSH tc 拉取并重新部署。

用法：
    python deploy.py                     # 交互输入提交说明
    python deploy.py -m "修复录制状态"    # 直接指定提交说明
    python deploy.py --dry-run           # 只打印将执行的命令，不改动任何东西
    python deploy.py -f                  # 强制部署：跳过部署前停录与等待保存

真实部署前会调用服务 API 停止正在运行的录制任务，等待录音全部落盘后才执行
重新部署，避免重启容器时丢失文件。需要管理员密码（--password / 环境变量
RECORDER_DEPLOY_PASSWORD / 交互输入）；用户名默认从服务器 .auth.json 读取。
--force 可跳过该守卫，但可能丢失未保存的录音。

默认在本地通过 SSH 别名 tc 连接 ~/live-recorder-system；若识别到脚本已在
服务器上，则直接在当前目录拉取并重新部署，不做提交/推送、也不调用 ssh。
识别依次看：脚本所在目录是否为部署目录、ssh tc 返回的主机名是否与本机一致、
当前目录是否正运行 recorder 容器。可用 --on-server / --local 强制指定模式。

拉取后执行 docker compose up -d --build --wait，可用 --deploy-command 换成
服务器上的其他重新部署命令。脚本不保存任何 IP 或密钥，只用 ssh tc 别名。

服务器 git pull 使用 HTTP/1.1 并对低速连接设上限，遇到 GnuTLS 中断等瞬时
网络错误会自动重试（--git-retries / --git-retry-delay）。所有远程命令都有
硬超时（--cmd-timeout / --git-timeout），避免半开连接或 compose --wait 无限挂起。
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
DEFAULT_HOST = "tc"
DEFAULT_DIR = "~/live-recorder-system"
DEFAULT_DEPLOY_CMD = "docker compose up -d --build --wait"
DEFAULT_HEALTH_URL = "http://127.0.0.1:8888/healthz"
DEFAULT_LOGS_CMD = "docker compose logs --tail 50 recorder"
DEFAULT_STOP_TIMEOUT = 900
DEFAULT_STOP_POLL = 5
# 单条命令/网络操作的硬超时，防止半开连接或 compose --wait 无限挂起
DEFAULT_CMD_TIMEOUT = 1800
DEFAULT_GIT_TIMEOUT = 300
DEFAULT_GIT_RETRIES = 3
DEFAULT_GIT_RETRY_DELAY = 3

_dry_run = False


# 在服务器上执行：调用现有登录/状态/停止接口，直到没有运行中任务且录音全部落盘。
# 内联执行是因为首次部署时服务器代码尚未更新，守卫逻辑不能依赖仓库里的新文件。
_GUARD_SOURCE = r'''
import http.cookiejar, json, os, sys, time, urllib.error, urllib.request
from pathlib import Path

IN_PROGRESS = {"recording", "stopping", "saving", "queued", "running"}


def main():
    p = json.loads(os.environ["RECORDER_DEPLOY_GUARD"])
    base = p["api_url"].rstrip("/")
    password = os.environ.get("RECORDER_DEPLOY_PASSWORD", "")
    username = p.get("username", "")
    auth_file = Path(p["auth_file"]).expanduser()
    if not username:
        try:
            username = json.loads(auth_file.read_text(encoding="utf-8"))["username"]
        except Exception as exc:
            raise SystemExit("[停录守卫] 无法从 %s 读取用户名：%s；请用 --username 指定" % (auth_file, exc))
    if not password:
        env_file = auth_file.parent / ".env"
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    if key.strip() == "RECORDER_DEPLOY_PASSWORD":
                        password = value.strip().strip('"').strip("'")
                        break
        except Exception as exc:
            raise SystemExit("[停录守卫] 无法从 %s 读取 RECORDER_DEPLOY_PASSWORD：%s" % (env_file, exc))
    if not username or not password:
        raise SystemExit("[停录守卫] 缺少管理员凭据：请在服务器 %s 中设置 RECORDER_DEPLOY_PASSWORD，或用 --password 提供；.auth.json 只有密码哈希，无法还原密码" % (auth_file.parent / ".env"))

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def api(path, method="GET", payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
        with opener.open(req, timeout=20) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else None

    api("/api/login", "POST", {"username": username, "password": password})

    pending, failed = {}, {}
    deadline = time.monotonic() + float(p["timeout"])
    poll = max(1, int(p["poll"]))
    clean = 0
    last_running = None
    notified = set()
    while True:
        status = api("/api/status") or {}
        running = sorted(int(x) for x in status.get("running", []))
        records = api("/api/recordings") or []
        for rec in records:
            stage = (rec.get("processing") or {}).get("save") or {}
            state, rid = stage.get("status", ""), int(rec["id"])
            if state in IN_PROGRESS:
                pending.setdefault(rid, rec.get("task_id"))
            elif rid in pending:
                pending.pop(rid)
                if state == "completed" and rec.get("file_exists"):
                    print("[停录守卫] 录音 %s 已保存" % rid, flush=True)
                else:
                    failed[rid] = stage.get("error") or state

        if running != last_running:
            print("[停录守卫] 正在检查/录制：%s" % (running or "无"), flush=True)
            last_running = running
        for tid in running:
            try:
                result = api("/api/tasks/%s/stop" % tid, "POST") or {}
            except urllib.error.HTTPError as exc:
                if exc.code not in (400, 404):  # 竞态：任务刚好结束
                    raise
                result = {}
            if result.get("ok") and tid not in notified:
                print("[停录守卫] 已请求任务 %s 停止" % tid, flush=True)
                notified.add(tid)

        if not running and not pending:
            clean += 1
            if clean >= 2:  # 连续两轮干净，降低调度器刚启动新任务的风险
                if failed:
                    detail = "；".join("录音 %s：%s" % (k, v or "保存失败") for k, v in failed.items())
                    raise SystemExit("[停录守卫] 有录音保存失败，已中止部署：%s" % detail)
                print("[停录守卫] 录制已停止且文件保存完成，可以继续部署", flush=True)
                return
        else:
            clean = 0

        if time.monotonic() >= deadline:
            raise SystemExit("[停录守卫] 等待超时（%s 秒）：运行中任务 %s，未保存录音 %s。请人工检查后重试，或加 --force 强制部署。" % (
                p["timeout"], running, sorted(pending)))
        time.sleep(poll)


if __name__ == "__main__":
    main()
'''


class DeployError(RuntimeError):
    pass


def display(cmd: list[str]) -> str:
    parts = [str(part) for part in cmd]
    if parts[0] == "ssh" and len(parts) >= 4:
        return f"ssh {parts[-2]} {shlex.quote(parts[-1])}"
    return shlex.join(parts)


def run(cmd: list[str], *, capture: bool = False, check: bool = True, mutating: bool = False,
        label: str | None = None, timeout: int | None = DEFAULT_CMD_TIMEOUT) -> str:
    print(f"$ {label or display(cmd)}", flush=True)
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
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise DeployError(f"找不到命令：{cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        out = (exc.stderr or exc.stdout or b"")
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        detail = out.strip()
        if detail:
            print(detail, file=sys.stderr)
        raise DeployError(f"命令超时（{timeout} 秒）：{display(cmd)}") from exc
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


def git_pull_script(retries: int, delay: int) -> str:
    """构造 POSIX sh 的 git pull：HTTP/1.1 降级 + 低速断开 + 瞬时错误重试。

    GitHub 的 GnuTLS recv error (-110) 多由 HTTP/2 连接被中途切断引起；
    强制 HTTP/1.1 并对低速连接设上限，可让卡住的传输尽快失败后重试。
    """
    pull = ("git -c http.version=HTTP/1.1 -c http.lowSpeedLimit=1024 "
            "-c http.lowSpeedTime=30 pull --ff-only")
    attempts = max(1, retries)
    if attempts == 1:
        return pull
    # until 的条件命令不受 set -e 影响，失败时会进入循环体而不是直接退出
    return (f"n=0; until {pull}; do n=$((n+1)); "
            f"if [ \"$n\" -ge {attempts} ]; then "
            f"echo '[git pull] 连续 {attempts} 次失败，已停止重试' >&2; exit 1; fi; "
            f"echo \"[git pull] 连接中断，{delay}s 后重试（$n/{attempts}）\" >&2; sleep {delay}; done")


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
    parser.add_argument("-f", "--force", action="store_true", help="强制部署：跳过部署前停止录制与等待文件保存（可能丢失未保存的录音）")
    parser.add_argument("--username", default=os.environ.get("RECORDER_DEPLOY_USERNAME", ""), help="管理员用户名；不传则读取服务器 .auth.json 中的用户名")
    parser.add_argument("--password", default=os.environ.get("RECORDER_DEPLOY_PASSWORD", ""), help="管理员密码；也可通过环境变量 RECORDER_DEPLOY_PASSWORD 提供，或交互输入")
    parser.add_argument("--guard-python", default=os.environ.get("RECORDER_DEPLOY_PYTHON", "python3"), help="服务器上执行守卫的 Python 命令（默认 python3）")
    parser.add_argument("--stop-timeout", type=int, default=DEFAULT_STOP_TIMEOUT, help="等待录制保存的最长秒数（默认 900）")
    parser.add_argument("--stop-poll", type=int, default=DEFAULT_STOP_POLL, help="守卫轮询间隔秒数（默认 5）")
    parser.add_argument("--cmd-timeout", type=int, default=int(os.environ.get("RECORDER_CMD_TIMEOUT", DEFAULT_CMD_TIMEOUT)),
                        help="单条远程命令的硬超时秒数，防止网络半开或 compose --wait 无限挂起（默认 1800）")
    parser.add_argument("--git-timeout", type=int, default=int(os.environ.get("RECORDER_GIT_TIMEOUT", DEFAULT_GIT_TIMEOUT)),
                        help="本地 git 网络操作的超时秒数（默认 300）")
    parser.add_argument("--git-retries", type=int, default=int(os.environ.get("RECORDER_GIT_RETRIES", DEFAULT_GIT_RETRIES)),
                        help="服务器 git pull 遇到瞬时网络错误时的重试次数（默认 3，0 表示不重试）")
    parser.add_argument("--git-retry-delay", type=int, default=int(os.environ.get("RECORDER_GIT_RETRY_DELAY", DEFAULT_GIT_RETRY_DELAY)),
                        help="git pull 重试间隔秒数（默认 3）")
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
        # ssh 自带 ConnectTimeout=10；这里再设总超时，避免命令在远端挂起时拖死模式探测
        remote_host = run(ssh_cmd(args.host, "hostname"), capture=True, check=False, timeout=30)
        if remote_host:
            return "server" if remote_host == socket.gethostname() else "local"

    # 3. ssh 不通时，看当前目录是否正跑着 recorder 容器。
    if shutil.which("docker"):
        services = run(["docker", "compose", "ps", "--status", "running", "--format", "{{.Service}}"],
                       capture=True, check=False, timeout=30)
        if services and "recorder" in services.splitlines():
            return "server"

    return "local"


def guard_recordings(remote, args: argparse.Namespace, mode: str) -> None:
    """真实部署前停止正在运行的录制任务，并等待所有录音落盘。"""
    if args.force:
        print("\n[停录守卫] --force：跳过停止录制与保存等待，直接部署（可能丢失未保存的录音）。", flush=True)
        return
    if _dry_run:
        print("\n[停录守卫] dry-run：跳过停止录制与保存等待（真实部署前会执行）。", flush=True)
        return

    password = args.password
    # 密码留空时由服务器守卫从部署目录 .env 的 RECORDER_DEPLOY_PASSWORD 自动读取；
    # 这样本地无需输入，也避免在命令行历史中留下明文。
    if not password:
        print("[停录守卫] 本地未提供密码，将由服务器从 .env 的 RECORDER_DEPLOY_PASSWORD 读取。", flush=True)

    parts = urlsplit(args.health_url)
    api_url = f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else args.health_url.rsplit("/", 1)[0]
    # 守卫脚本在服务器（Linux）执行，路径必须用正斜杠，避免 Windows 反斜杠
    # 经 json.dumps + 多层 shell 传输后被吞掉导致 JSONDecodeError。
    remote_dir = str(ROOT) if mode == "server" else args.remote_dir
    auth_file = remote_dir.replace("\\", "/").rstrip("/") + "/.auth.json"
    params = {
        "api_url": api_url,
        "auth_file": auth_file,
        "username": args.username,
        "timeout": max(1, args.stop_timeout),
        "poll": max(1, args.stop_poll),
    }
    encoded = base64.b64encode(_GUARD_SOURCE.encode("utf-8")).decode("ascii")
    inner = 'import base64;exec(base64.b64decode("' + encoded + '"))'
    script = (f"RECORDER_DEPLOY_GUARD={shlex.quote(json.dumps(params, ensure_ascii=False))} "
              f"RECORDER_DEPLOY_PASSWORD={shlex.quote(password)} "
              f"{shlex.quote(args.guard_python)} -c {shlex.quote(inner)}")

    print("\n[停录守卫] 检查并停止正在运行的录制任务，等待文件保存完成后再部署……", flush=True)
    try:
        # 守卫内部有 stop_timeout deadline；外层超时留 120s 余量给 API 轮询开销
        remote(script, label=f"{args.guard_python} <停录守卫>（在服务器执行）",
               timeout=max(args.stop_timeout + 120, args.cmd_timeout))
    except DeployError:
        raise DeployError("停止录制或等待文件保存失败，已中止部署；请检查录制状态后重试，或加 --force 强制部署") from None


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
            run(["git", "pull", "--rebase", "origin", branch], mutating=True, timeout=args.git_timeout)
        except DeployError:
            print("变基冲突：解决后执行 git rebase --continue，或执行 git rebase --abort 放弃；处理完再重跑本脚本。", file=sys.stderr)
            raise
        run(["git", "push", "origin", branch], mutating=True, timeout=args.git_timeout)

    guard_recordings(remote, args, mode)

    print("\n[2/3] 拉取并重新部署" if mode == "server" else "\n[4/5] 服务器拉取并重新部署", flush=True)
    pull = git_pull_script(args.git_retries, max(0, args.git_retry_delay))
    deploy_script = f"set -e; cd {qdir}; {pull}; {args.deploy_command}"
    # 远程命令整体设硬超时：覆盖 git pull 重试 + 镜像构建 + compose --wait。
    remote(deploy_script, mutating=True, timeout=args.cmd_timeout)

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
