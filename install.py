#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""直播录制系统 · 跨平台环境初始化（macOS / Linux / Windows）

幂等：已安装的步骤自动跳过；首次启动前需设置管理员账号。

用法：
    python3 install.py                # 全自动安装（已装跳过）
    python3 install.py --check        # 只体检，不改动任何东西
    python3 install.py --no-drivers   # 跳过虚拟声卡（BlackHole / null-sink / VB-Cable）
    python3 install.py --force        # 强制重装 playwright 浏览器
    python3 install.py --skip ffmpeg,audio   # 跳过指定步骤

退出码：0=就绪（可能有 WARN）  1=有硬错误
仅依赖 Python 标准库，可用系统 python3 直接运行。
"""
from __future__ import annotations

import argparse
import ctypes.util
import os
import platform
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
except Exception:
    pass

ROOT = Path(__file__).resolve().parent
VENV_DIR = ROOT / ".venv"
REQ_FILE = ROOT / "requirements.txt"
IS_WIN = platform.system() == "Windows"
IS_MAC = platform.system() == "Darwin"
IS_LINUX = platform.system() == "Linux"
VENV_PY = VENV_DIR / ("Scripts/python.exe" if IS_WIN else "bin/python")
MIN_PY = (3, 10)

COLOR = sys.stdout.isatty() and not IS_WIN
C_OK, C_SKIP, C_WARN, C_ERR, C_DIM, C_END = (
    "\033[32m", "\033[36m", "\033[33m", "\033[31m", "\033[2m", "\033[0m"
) if COLOR else ("", "", "", "", "", "")

DRY = False          # --check：只检查
FORCE = False        # --force：强制重装
NO_DRIVERS = False   # --no-drivers
SKIP_STEPS = set()   # --skip
RESULTS = []         # (step, status, detail)
APT_UPDATED = False


# ---------------------------------------------------------------- 基础工具
def paint(txt, code):
    return f"{code}{txt}{C_END}" if code else txt


def record(step, status, detail=""):
    RESULTS.append((step, status, detail))
    tag = {
        "OK": paint("[ OK ]", C_OK),
        "SKIP": paint("[SKIP]", C_SKIP),
        "INSTALL": paint("[GO  ]", C_WARN),
        "WARN": paint("[WARN]", C_WARN),
        "ERR": paint("[FAIL]", C_ERR),
        "INFO": paint("[ .. ]", C_DIM),
    }.get(status, f"[{status}]")
    print(f"{tag} {step}" + (f"  {paint(detail, C_DIM)}" if detail else ""))


def info(msg):
    print(paint(f"       {msg}", C_DIM))


def mark_last(status, detail):
    """静默修正最后一条记录（用于 INSTALL → OK 收尾）。"""
    if RESULTS:
        RESULTS[-1] = (RESULTS[-1][0], status, detail)


def find_exe(name, extra=()):
    p = shutil.which(name)
    if p:
        return p
    for cand in extra:
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def find_ffmpeg():
    extra = []
    if IS_MAC:
        extra = ["/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"]
    elif IS_WIN:
        extra = [r"C:\ffmpeg\bin\ffmpeg.exe", r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"]
    return find_exe("ffmpeg", extra)


def find_brew():
    return find_exe("brew", ["/opt/homebrew/bin/brew", "/usr/local/bin/brew"])


def sudo(cmd):
    """返回带 sudo 的命令；无 sudo 且非 root 时返回 None。"""
    cmd = [str(x) for x in cmd]
    if IS_WIN:
        return cmd
    if os.geteuid() == 0:
        return cmd
    s = shutil.which("sudo")
    return [s] + cmd if s else None


def run(cmd, capture=True, cwd=ROOT, timeout=None):
    """执行命令；命令不存在返回 None。"""
    if cmd is None:
        return None
    cmd = [str(x) for x in cmd]
    try:
        return subprocess.run(
            cmd, capture_output=capture, text=True, cwd=str(cwd),
            timeout=timeout, errors="replace",
        )
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return None
    except subprocess.TimeoutExpired:
        return None


def out(p):
    if p is None:
        return ""
    return ((p.stdout or "") + "\n" + (p.stderr or "")).strip()


def rc(p):
    """命令返回码；命令不存在视为 127。"""
    return 127 if p is None else p.returncode


def do_run(cmd, timeout=None):
    """执行安装类命令（实时输出，便于看进度/输密码）。返回 (ok, 说明)。"""
    if cmd is None:
        return False, "缺少 sudo 权限，请手动执行"
    cmd = [str(x) for x in cmd]
    print(paint("       $ " + " ".join(cmd), C_DIM))
    p = run(cmd, capture=False, timeout=timeout)
    if p is None:
        return False, "命令不可用"
    return p.returncode == 0, f"exit {p.returncode}"


def pkg_install(pkgs):
    """跨发行版装系统包。返回 (ok, 说明)。"""
    global APT_UPDATED
    if shutil.which("apt-get"):
        if not APT_UPDATED:
            APT_UPDATED = True
            do_run(sudo(["apt-get", "update", "-y"]), timeout=300)
        return do_run(sudo(["apt-get", "install", "-y", "--no-install-recommends"] + list(pkgs)), timeout=900)
    if shutil.which("dnf"):
        return do_run(sudo(["dnf", "install", "-y"] + list(pkgs)), timeout=900)
    if shutil.which("yum"):
        return do_run(sudo(["yum", "install", "-y"] + list(pkgs)), timeout=900)
    if shutil.which("zypper"):
        return do_run(sudo(["zypper", "install", "-y"] + list(pkgs)), timeout=900)
    if shutil.which("pacman"):
        return do_run(sudo(["pacman", "-Sy", "--noconfirm"] + list(pkgs)), timeout=900)
    return False, "未识别的包管理器"


def winget_install(pkg_id):
    w = shutil.which("winget")
    if not w:
        return False, "未检测到 winget（可从 Microsoft Store 装「应用安装程序」）"
    return do_run([w, "install", "-e", "--id", pkg_id, "--accept-package-agreements",
                   "--accept-source-agreements", "--silent"], timeout=1800)


# ---------------------------------------------------------------- 步骤 1：Python
def step_python():
    v = sys.version_info
    if v[:2] >= MIN_PY:
        record("Python 解释器", "OK", f"{v.major}.{v.minor}.{v.micro}  {sys.executable}")
    else:
        record("Python 解释器", "ERR", f"当前 {v.major}.{v.minor}，需要 >= 3.10")
        info("请用 install.sh / install.bat 重新引导，或手动装 Python 3.10~3.12")
        return False
    return True


# ---------------------------------------------------------------- 步骤 2：虚拟环境
def venv_ok():
    if not VENV_PY.exists():
        return False
    p = run([VENV_PY, "-c", "import sys;sys.exit(0 if sys.version_info>=(3,10) else 1)"])
    return p is not None and p.returncode == 0


def step_venv():
    if venv_ok():
        p = run([VENV_PY, "-c", "import sys;print('%d.%d.%d'%sys.version_info[:3])"])
        record("虚拟环境 .venv", "SKIP", out(p))
        return True

    if DRY:
        record("虚拟环境 .venv", "WARN", "缺失，--check 未创建")
        return True

    if VENV_DIR.exists():
        record("虚拟环境 .venv", "WARN", "现有环境不可用，重建")
        shutil.rmtree(VENV_DIR, ignore_errors=True)
    else:
        record("虚拟环境 .venv", "INSTALL", "创建中")

    p = run([sys.executable, "-m", "venv", str(VENV_DIR)])
    if p is None or p.returncode != 0:
        detail = out(p)[-400:]
        if IS_LINUX:
            info("创建失败，尝试补装 venv 组件…")
            ver_pkg = f"python{sys.version_info.major}.{sys.version_info.minor}-venv"
            pkg_install([ver_pkg, "python3-venv", "python3-pip"])
            p = run([sys.executable, "-m", "venv", str(VENV_DIR)])
        if p is None or p.returncode != 0:
            record("虚拟环境 .venv", "ERR", detail or "venv 创建失败")
            info("Debian/Ubuntu 请先: sudo apt install -y python3-venv python3-pip")
            return False

    if not venv_ok():
        record("虚拟环境 .venv", "ERR", "创建后不可用")
        return False
    p = run([VENV_PY, "-c", "import sys;print('%d.%d.%d'%sys.version_info[:3])"])
    mark_last("OK", f"已创建 {out(p)}")
    return True


# ---------------------------------------------------------------- 步骤 3：pip 依赖
def pinned(name):
    if not REQ_FILE.exists():
        return None
    for line in REQ_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "==" not in line:
            continue
        k, v = line.split("==", 1)
        if k.strip().lower() == name:
            return v.strip()
    return None


def installed_version(mod):
    p = run([VENV_PY, "-c", f"import importlib.metadata as m;print(m.version({mod!r}))"])
    if p is None or p.returncode != 0:
        return None
    return (p.stdout or "").strip() or None


def step_deps():
    mods = ["fastapi", "uvicorn", "apscheduler", "playwright"]
    missing = [m for m in mods if installed_version(m) is None]
    pin = pinned("playwright")
    cur = installed_version("playwright")
    version_bad = bool(pin and cur and cur != pin)

    if not missing and not version_bad:
        record("Python 依赖", "SKIP", f"playwright {cur} 等 {len(mods)} 个包已就绪")
        return True

    if DRY:
        why = f"缺失 {missing}" if missing else ""
        if version_bad:
            why = (why + " " if why else "") + f"版本 {cur} != {pin}"
        record("Python 依赖", "WARN", (why + "（--check 未安装）").strip())
        return True

    record("Python 依赖", "INSTALL", f"pip install -r requirements.txt（缺 {', '.join(missing) or '版本校正'}）")
    ok, detail = do_run([VENV_PY, "-m", "pip", "install", "--disable-pip-version-check", "-r", REQ_FILE],
                        timeout=1800)
    if not ok:
        record("Python 依赖", "ERR", detail)
        info("网络慢可试: PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple python3 install.py")
        return False

    still = [m for m in mods if installed_version(m) is None]
    if still:
        record("Python 依赖", "ERR", f"仍缺 {still}")
        return False
    mark_last("OK", f"已安装 playwright {installed_version('playwright')} 等 {len(mods)} 个包")
    return True


# ---------------------------------------------------------------- 步骤 4：playwright 浏览器
def pw_cache_bases():
    if IS_WIN:
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return [base / "ms-playwright"]
    if IS_MAC:
        return [Path.home() / "Library" / "Caches" / "ms-playwright"]
    return [Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "ms-playwright"]


def pw_chromium_dirs():
    found = []
    for base in pw_cache_bases():
        if base.is_dir():
            for d in sorted(base.glob("chromium-*")):
                if d.is_dir() and any(d.iterdir()):
                    found.append(d)
    return found


def step_pw_browser():
    dirs = pw_chromium_dirs()
    if dirs and not FORCE:
        record("Playwright 浏览器", "SKIP", f"{dirs[-1].name} 已存在")
        return True
    if DRY:
        record("Playwright 浏览器", "WARN", "缺失，--check 未安装")
        return True

    record("Playwright 浏览器", "INSTALL", "playwright install chromium（约 150MB，首次较慢）")
    ok, detail = do_run([VENV_PY, "-m", "playwright", "install", "chromium"], timeout=3600)
    if not ok:
        record("Playwright 浏览器", "ERR", detail)
        if IS_LINUX:
            info("Linux 上若报缺系统库，请跑: sudo .venv/bin/python -m playwright install-deps chromium")
        return False
    return True


def lib_present():
    for n in ("nss3", "nspr4", "atk-1.0", "gbm"):
        if not ctypes.util.find_library(n):
            return False
    return True


def step_pw_deps():
    if not IS_LINUX:
        return True
    if lib_present():
        record("Chromium 系统库", "SKIP", "libnss3/libnspr4/libatk/libgbm 已存在")
        return True
    if DRY:
        record("Chromium 系统库", "WARN", "缺失，--check 未安装")
        return True

    record("Chromium 系统库", "INSTALL", "playwright install-deps chromium（需 sudo）")
    ok, detail = do_run(sudo([VENV_PY, "-m", "playwright", "install-deps", "chromium"]), timeout=1800)
    if not ok:
        record("Chromium 系统库", "WARN", f"{detail}；如启动浏览器报错请手动执行上面命令")
        return True
    return True


# ---------------------------------------------------------------- 步骤 5：ffmpeg
def step_ffmpeg():
    ff = find_ffmpeg()
    if ff:
        on_path = bool(shutil.which("ffmpeg"))
        record("ffmpeg", "SKIP", ff)
        if not on_path and not IS_MAC:
            info("注意：ffmpeg 不在 PATH，Linux/Windows 下建议加入 PATH 或软链到 /usr/local/bin")
        return True
    if DRY:
        record("ffmpeg", "WARN", "缺失，--check 未安装")
        return True

    if IS_MAC:
        brew = find_brew()
        if not brew:
            record("ffmpeg", "ERR", "未检测到 Homebrew")
            info("先装 Homebrew: /bin/bash -c \"$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)\"")
            info("或手动下载静态包: https://evermeet.cx/ffmpeg/")
            return False
        record("ffmpeg", "INSTALL", "brew install ffmpeg")
        ok, detail = do_run([brew, "install", "ffmpeg"], timeout=3600)
    elif IS_LINUX:
        record("ffmpeg", "INSTALL", "系统包管理器安装 ffmpeg")
        ok, detail = pkg_install(["ffmpeg"])
    else:
        record("ffmpeg", "INSTALL", "winget install Gyan.FFmpeg")
        ok, detail = winget_install("Gyan.FFmpeg")
        if not ok:
            info("未装成功可手动下载: https://www.gyan.dev/ffmpeg/builds/ 解压后把 bin 加入 PATH")

    found = find_ffmpeg()
    if not found:
        record("ffmpeg", "ERR", detail)
        info("Windows 装完需重开终端，让 PATH 生效")
        return False
    return True


# ---------------------------------------------------------------- 步骤 6：系统音设备
def hal_drivers():
    d = Path("/Library/Audio/Plug-Ins/HAL")
    return sorted(p.name for p in d.glob("*.driver")) if d.is_dir() else []


def step_audio_mac():
    bh = [d for d in hal_drivers() if "BlackHole" in d]
    if bh:
        record("虚拟声卡 BlackHole", "SKIP", ", ".join(bh))
    elif DRY:
        record("虚拟声卡 BlackHole", "WARN", "缺失，--check 未安装")
    else:
        brew = find_brew()
        if not brew:
            record("虚拟声卡 BlackHole", "ERR", "未检测到 Homebrew，无法自动安装")
            info("手动下载: https://existential.audio/blackhole/ （选 2ch，安装后重启）")
        else:
            record("虚拟声卡 BlackHole", "INSTALL", "brew install --cask blackhole-2ch（会要求输入密码）")
            ok, detail = do_run([brew, "install", "--cask", "blackhole-2ch"], timeout=1800)
            if not ok:
                record("虚拟声卡 BlackHole", "ERR", detail)
            else:
                do_run(sudo(["killall", "coreaudiod"]))
                record("虚拟声卡 BlackHole", "OK", "已安装，音频驱动已重载")

    # 多输出设备无法脚本化，给出一次性指引
    if not any("Multi-Output" in d or "多输出" in d for d in hal_drivers()):
        record("多输出设备", "WARN", "需手动配置（一次性）")
        info("打开「音频 MIDI 设置」→ 左下 + → 创建「多输出设备」")
        info("勾选「MacBook Pro扬声器」+「BlackHole 2ch」，然后系统声音输出切到该设备")
        info("这样你能同时听到声音，录制系统音也正常")
    return True


def step_audio_linux():
    pactl = shutil.which("pactl")
    if not pactl:
        if DRY:
            record("PulseAudio", "WARN", "缺 pactl，--check 未安装")
            return True
        record("PulseAudio", "INSTALL", "安装 pulseaudio-utils")
        if shutil.which("pipewire"):
            pkg_install(["pipewire-pulse", "pulseaudio-utils"])
        else:
            pkg_install(["pulseaudio", "pulseaudio-utils"])
        pactl = shutil.which("pactl")

    # 1) 持久化配置：~/.config/pulse/default.pa
    cfg = Path.home() / ".config" / "pulse" / "default.pa"
    text = cfg.read_text(encoding="utf-8", errors="replace") if cfg.is_file() else ""
    if "sink_name=recording" in text:
        record("虚拟 sink 配置", "SKIP", str(cfg))
    elif DRY:
        record("虚拟 sink 配置", "WARN", f"未配置，--check 未写入 {cfg}")
    else:
        cfg.parent.mkdir(parents=True, exist_ok=True)
        block = ""
        if ".include" not in text and "module-udev-detect" not in text:
            block += ".include /etc/pulse/default.pa\n"
        block += (
            "# --- live-recorder: 虚拟声卡（ffmpeg 录其 monitor）---\n"
            "load-module module-null-sink sink_name=recording "
            "sink_properties=device.description=recording\n"
            "set-default-sink recording\n"
        )
        with cfg.open("a", encoding="utf-8") as f:
            f.write(("" if text.endswith("\n") or not text else "\n") + block)
        record("虚拟 sink 配置", "OK", str(cfg))

    if not pactl:
        record("PulseAudio 运行时", "ERR", "pactl 不可用")
        return False

    # 2) 确保 pulse 服务在跑
    if rc(run([pactl, "info"])) != 0:
        info("pulse 服务未运行，尝试启动…")
        if shutil.which("systemctl"):
            for unit in ("pipewire", "pipewire-pulse", "wireplumber"):
                run([shutil.which("systemctl"), "--user", "start", unit])
        if rc(run([pactl, "info"])) != 0 and shutil.which("pulseaudio"):
            run([shutil.which("pulseaudio"), "--start", "--exit-idle-time=-1"])
        if rc(run([pactl, "info"])) != 0:
            record("PulseAudio 运行时", "WARN", "无法连接 pulse server")
            info("无登录会话的服务器需常驻: pulseaudio --start --exit-idle-time=-1")
            info("并执行一次: loginctl enable-linger $USER（当前用户 systemd 常驻）")
            return True

    # 3) 运行时挂载 sink + 设为默认输出
    sinks = out(run([pactl, "list", "short", "sinks"]))
    if "recording" not in sinks:
        run([pactl, "load-module", "module-null-sink", "sink_name=recording"])
        record("虚拟 sink 运行时", "OK", "已 load module-null-sink")
    else:
        record("虚拟 sink 运行时", "SKIP", "recording sink 已存在")

    run([pactl, "set-default-sink", "recording"])
    cur = out(run([pactl, "get-default-sink"])).strip()
    if cur == "recording":
        record("默认输出设备", "OK", "recording（Chrome 声音会进虚拟声卡）")
        info("自己也想听: pactl load-module module-combine-sink sink_name=rec+speaker "
             "slaves=recording,<真实sink名>")
    else:
        record("默认输出设备", "WARN", f"当前为 {cur or '未知'}，若非 recording 需手动 pactl set-default-sink recording")
    info("ffmpeg 录制源默认 recording.monitor（linux.py 已内置，无需设环境变量）")
    return True


def step_audio_win():
    ff = find_ffmpeg()
    if not ff:
        record("虚拟声卡 VB-Cable", "WARN", "ffmpeg 未就绪，装完后重跑本脚本可自动检测")
        return True
    txt = out(run([ff, "-hide_banner", "-f", "dshow", "-list_devices", "true", "-i", "dummy"]))
    if "CABLE Output" in txt:
        record("虚拟声卡 VB-Cable", "SKIP", "已检测到 CABLE Output")
        return True

    record("虚拟声卡 VB-Cable", "WARN", "未检测到，需手动安装（无静默安装包）")
    info("1) 下载 https://vb-audio.com/Cable/ 的 VBCABLE_Driver_Pack")
    info("2) 右键 VBCABLE_Setup_x64.exe → 以管理员身份运行 → Install Driver")
    info("3) 重启电脑；声音设置里把「播放」默认设备设为 CABLE Input")
    info("4) 再跑一次本脚本确认检测通过")
    info("若设备名不是「CABLE Output (VB-Audio Virtual Cable)」，用环境变量覆盖:")
    info('   set VBCABLE_DEVICE=audio=<你的设备名>')
    if not DRY:
        info("（Windows 端建议保持有桌面登录会话，且 RECORDER_HEADLESS=0 为默认值）")
    return True


def step_audio():
    if IS_MAC:
        return step_audio_mac()
    if IS_LINUX:
        return step_audio_linux()
    return step_audio_win()


# ---------------------------------------------------------------- 冒烟测试
def step_smoke():
    code = (
        "import importlib.metadata as m\n"
        "mods=['fastapi','uvicorn','apscheduler','playwright']\n"
        "print(' '.join(f'{x}={m.version(x)}' for x in mods))\n"
        "from app.recorder import current_recorder, detect_ffmpeg\n"
        "print('recorder=' + type(current_recorder()).__name__, 'ffmpeg=' + detect_ffmpeg())\n"
    )
    p = run([VENV_PY, "-c", code])
    if p is None or p.returncode != 0:
        record("冒烟测试", "ERR", out(p).splitlines()[-1] if out(p) else "导入失败")
        return False
    lines = [l for l in out(p).splitlines() if l.strip()]
    record("冒烟测试", "OK", lines[0] if lines else "")
    for l in lines[1:]:
        info(l)
    return True


# ---------------------------------------------------------------- 汇总
def summary():
    print()
    print("=" * 62)
    print(" 结果汇总")
    print("=" * 62)
    def dwidth(s):
        return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in s)

    width = max((dwidth(r[0]) for r in RESULTS), default=10)
    for step, status, detail in RESULTS:
        print(f" {step}{' ' * (width - dwidth(step))}  {status:<8} {detail}")
    bad = [r for r in RESULTS if r[1] in ("ERR",)]
    warn = [r for r in RESULTS if r[1] in ("WARN",)]
    print("=" * 62)

    if bad:
        print(paint(" 存在未解决的错误，先把上面 [FAIL] 处理掉再启动。", C_ERR))
        return 1
    if DRY:
        print(paint(" 体检完成（--check 未做任何改动）。去掉 --check 即可自动安装。", C_WARN))
        return 0

    python = r".venv\Scripts\python.exe" if IS_WIN else ".venv/bin/python"
    if not (ROOT / ".auth.json").is_file():
        print(" 首次使用，设置管理员账号：")
        print(f"   {python} run.py --setup-auth")
    print(" 环境就绪，启动：")
    print(f"   {python} run.py")
    print(" 浏览器打开 http://127.0.0.1:8000")
    if warn:
        print()
        print(paint(" 有 %d 项 WARN（多为须手动确认的项，如多输出设备/VB-Cable/默认 sink）：" % len(warn), C_WARN))
        for step, _, detail in warn:
            print(f"   - {step}: {detail}")
    return 0


# ---------------------------------------------------------------- main
STEPS = [
    ("venv", "虚拟环境", step_venv),
    ("deps", "Python 依赖", step_deps),
    ("browser", "Playwright 浏览器", step_pw_browser),
    ("pwdeps", "Chromium 系统库", step_pw_deps),
    ("ffmpeg", "ffmpeg", step_ffmpeg),
    ("audio", "系统音设备", step_audio),
]


def main():
    global DRY, FORCE, NO_DRIVERS, SKIP_STEPS
    ap = argparse.ArgumentParser(description="直播录制系统环境初始化（跨平台、幂等）")
    ap.add_argument("--check", action="store_true", help="只检查环境，不做任何改动")
    ap.add_argument("--force", action="store_true", help="强制重装 playwright 浏览器")
    ap.add_argument("--no-drivers", action="store_true", help="跳过虚拟声卡相关步骤")
    ap.add_argument("--skip", default="", help="跳过步骤，逗号分隔（venv,deps,browser,pwdeps,ffmpeg,audio）")
    args = ap.parse_args()

    DRY = args.check
    FORCE = args.force
    NO_DRIVERS = args.no_drivers
    SKIP_STEPS = {s.strip() for s in args.skip.split(",") if s.strip()}

    print()
    print(f" 直播录制系统 · 环境初始化   platform={platform.system()} "
          f"python={sys.version_info.major}.{sys.version_info.minor}")
    if DRY:
        print(paint(" 模式：--check（只体检，不改动）", C_WARN))
    print("-" * 62)

    if not step_python():
        return summary()

    for key, label, fn in STEPS:
        if key in SKIP_STEPS or (key == "audio" and NO_DRIVERS):
            record(label, "SKIP", "按参数跳过")
            continue
        if key == "pwdeps" and not IS_LINUX:
            continue
        try:
            fn()
        except Exception as e:  # 单步异常不中断整体
            record(label, "ERR", f"{type(e).__name__}: {e}")

    step_smoke()
    return summary()


if __name__ == "__main__":
    sys.exit(main())
