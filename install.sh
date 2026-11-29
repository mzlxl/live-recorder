#!/usr/bin/env bash
# 直播录制系统 · macOS / Linux 引导脚本
# 作用：找到（或装好）Python 3.10+，然后交给 install.py 做幂等安装。
# 用法：./install.sh            全自动
#       ./install.sh --check    只体检
set -uo pipefail
cd "$(dirname "$0")" || exit 1

PY=""
for c in python3.12 python3.11 python3.10 python3.13 python3; do
  if command -v "$c" >/dev/null 2>&1; then
    if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
      PY="$c"; break
    fi
  fi
done

if [ -z "$PY" ]; then
  echo "未找到 Python 3.10+，尝试自动安装…"
  if [ "$(uname -s)" = "Darwin" ]; then
    BREW=""
    for b in "$(command -v brew 2>/dev/null)" /opt/homebrew/bin/brew /usr/local/bin/brew; do
      [ -n "$b" ] && [ -x "$b" ] && { BREW="$b"; break; }
    done
    if [ -z "$BREW" ]; then
      echo "未检测到 Homebrew。请先安装："
      echo '  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
      echo "或从 https://www.python.org/downloads/ 安装 Python 3.12 后重跑本脚本"
      exit 1
    fi
    "$BREW" install python@3.12 || exit 1
    PY="$("$BREW" --prefix python@3.12)/bin/python3.12"
  else
    SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"
    if command -v apt-get >/dev/null 2>&1; then
      $SUDO apt-get update -y && $SUDO apt-get install -y --no-install-recommends python3 python3-venv python3-pip
    elif command -v dnf >/dev/null 2>&1; then
      $SUDO dnf install -y python3 python3-pip
    elif command -v yum >/dev/null 2>&1; then
      $SUDO yum install -y python3 python3-pip
    elif command -v pacman >/dev/null 2>&1; then
      $SUDO pacman -Sy --noconfirm python python-pip
    else
      echo "未识别的包管理器，请手动安装 Python 3.10+ 后重跑"; exit 1
    fi
    PY=python3
  fi
fi

echo "使用 Python: $PY ($("$PY" -c 'import sys;print("%d.%d.%d"%sys.version_info[:3])'))"
exec "$PY" install.py "$@"
