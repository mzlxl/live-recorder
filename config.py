# -*- coding: utf-8 -*-
"""全局配置。"""
import os
import platform
import re
import shutil
from pathlib import Path

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STORAGE_DIR = os.path.join(BASE_DIR, "storage", "recordings")
WEB_DIR = os.path.join(BASE_DIR, "web")
AUTH_FILE = Path(os.environ.get("RECORDER_AUTH_FILE", os.path.join(BASE_DIR, ".auth.json")))
MODEL_SETTINGS_FILE = Path(BASE_DIR) / ".model-settings.json"
AUTH_SECURE_COOKIE = os.environ.get("RECORDER_AUTH_SECURE_COOKIE", "0") == "1"

# 优先使用项目内的 Chromium，避免依赖全局 Playwright 浏览器缓存
_local_browsers = os.path.join(BASE_DIR, ".pw-browsers")
if os.path.isdir(_local_browsers):
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", _local_browsers)

HOST = os.environ.get("RECORDER_HOST", "127.0.0.1")
PORT = int(os.environ.get("RECORDER_PORT", "8000"))

# 轻量量化配置用于 Linux 服务器；桌面沿用本地 Whisper。
def whisper_cpp_model():
    return os.environ.get("RECORDER_WHISPER_CPP_MODEL") if platform.system() == "Linux" else None


def sensevoice_dir():
    """SenseVoice 轻量后端；模型文件不齐时返回 None 以便回退。"""
    if platform.system() != "Linux":
        return None
    directory = os.environ.get("RECORDER_SENSEVOICE_DIR", "").strip()
    if not directory:
        return None
    path = Path(directory)
    if not (path / "model.int8.onnx").is_file() or not (path / "tokens.txt").is_file():
        return None
    return str(path)


def transcript_backend():
    """返回 (后端, 模型位置)；轻量模式与录制互斥，桌面沿用本地 Whisper。"""
    directory = sensevoice_dir()
    if directory:
        return "sensevoice", directory
    model = whisper_cpp_model()
    if model:
        return "whisper_cpp", model
    return "desktop", None


# 录音封存分段时长（秒），云端转写会再按上传规格切小片。
PART_SECONDS = max(60, int(os.environ.get("RECORDER_PART_SECONDS", "3600")))
SILICONFLOW_BASE_URL = os.environ.get("RECORDER_SILICONFLOW_BASE_URL", "https://api.siliconflow.cn/v1").rstrip("/")
SILICONFLOW_API_KEY = os.environ.get("RECORDER_SILICONFLOW_API_KEY", "")
SILICONFLOW_MODEL = os.environ.get("RECORDER_SILICONFLOW_MODEL", "FunAudioLLM/SenseVoiceSmall")
GROQ_MODEL = "whisper-large-v3-turbo"
CLOUDFLARE_ASR_MODEL = "@cf/openai/whisper-large-v3-turbo"


def groq_settings():
    return {"base_url": "https://api.groq.com/openai/v1", "model": GROQ_MODEL,
            "api_key": (os.environ.get("RECORDER_GROQ_API_KEY") or os.environ.get("GROQ_API_KEY", "")).strip()}


def cloudflare_asr_settings():
    account = os.environ.get("RECORDER_CLOUDFLARE_ACCOUNT_ID", "").strip()
    token = os.environ.get("RECORDER_CLOUDFLARE_API_TOKEN", "").strip()
    valid_account = re.fullmatch(r"[0-9a-fA-F]{32}", account)
    return {"url": f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/{CLOUDFLARE_ASR_MODEL}",
            "api_key": token if valid_account else ""}


def siliconflow_settings():
    """专用环境变量优先；仅当 .model-settings.json 指向硅基流动时复用其 Key，避免用错服务的 Key。"""
    base, key, model = SILICONFLOW_BASE_URL, SILICONFLOW_API_KEY, SILICONFLOW_MODEL
    if not key:
        try:
            from app import knowledge
            settings = knowledge.model_settings()
            configured = (settings.get("base_url") or "").rstrip("/")
            if "siliconflow" in configured and settings.get("api_key"):
                base = configured
                key = settings["api_key"]
        except Exception:
            pass
    return {"base_url": base, "api_key": key, "model": model}


# 单次录制最大时长（秒），兜底防止检测失效录不停
MAX_RECORD_DURATION = int(os.environ.get("RECORDER_MAX_DURATION", str(12 * 3600)))
# 录制中轮询下播的间隔（秒）
POLL_INTERVAL = int(os.environ.get("RECORDER_POLL_INTERVAL", "30"))
# 连续多少次检测到下播才真正停止，避免弹幕/推荐位里的关键词造成误停
LIVE_END_CONFIRMATIONS = max(1, int(os.environ.get("RECORDER_LIVE_END_CONFIRMATIONS", "2")))
# 浏览器分片停滞或开始后一直无声的超时（秒）。0 表示关闭该检查
AUDIO_STALL_TIMEOUT = int(os.environ.get("RECORDER_AUDIO_STALL_TIMEOUT", "300"))
# 最大并发录制数：每路独立浏览器/采集器，超过上限直接拒绝
MAX_CONCURRENT_RECORDINGS = max(1, int(os.environ.get("RECORDER_MAX_CONCURRENT", "3")))

# 浏览器模式：Linux 服务器无显示器默认 headless（省资源），Mac/Windows 有头
HEADLESS = os.environ.get("RECORDER_HEADLESS", "1" if platform.system() == "Linux" else "0") == "1"

def _find_browser():
    """优先系统 Chrome/Edge（含 H.264/AAC 解码器），跨平台探测。"""
    override = os.environ.get("RECORDER_BROWSER", "").strip()
    if override:
        if os.path.isfile(override):
            return override
        return shutil.which(override)  # 也允许填 PATH 中的命令名，如 google-chrome

    system = platform.system()
    if system == "Windows":
        paths = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        ]
    elif system == "Darwin":
        paths = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            os.path.expanduser("~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            os.path.expanduser("~/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        ]
    else:
        paths = []
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
                     "microsoft-edge", "microsoft-edge-stable"):
            found = shutil.which(name)
            if found:
                return found

    for path in paths:
        if os.path.isfile(path):
            return path
    return None


# 优先用系统 Chrome/Edge：Playwright 自带 Chromium 缺少 H.264/AAC 解码器，
# 抖音直播等常见直播流无法解码，会表现为「加载中」且录不到声音。
BROWSER_EXECUTABLE = _find_browser()


def browser_available():
    """系统浏览器或已安装的 Playwright Chromium 至少有一个可用。"""
    if BROWSER_EXECUTABLE:
        return True
    roots = []
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        roots.append(os.environ["PLAYWRIGHT_BROWSERS_PATH"])
    if os.path.isdir(_local_browsers):
        roots.append(_local_browsers)
    if platform.system() == "Windows":
        roots.append(os.path.join(os.environ.get("LOCALAPPDATA", ""), "ms-playwright"))
    elif platform.system() == "Darwin":
        roots.append(os.path.expanduser("~/Library/Caches/ms-playwright"))
    else:
        roots.append(os.path.expanduser("~/.cache/ms-playwright"))
    for root in roots:
        try:
            if any(name.startswith("chromium-") for name in os.listdir(root)):
                return True
        except OSError:
            pass
    return False


# 浏览器启动参数：Linux 服务器精简参数，省内存、适配容器环境
BROWSER_ARGS = ["--autoplay-policy=no-user-gesture-required"]
if platform.system() == "Linux":
    BROWSER_ARGS += [
        "--disable-gpu",            # 无 GPU，禁用省资源
        "--no-sandbox",             # 容器/非特权环境
        "--disable-dev-shm-usage",  # /dev/shm 过小时用 /tmp 避免崩溃
        "--disable-extensions",
        "--disable-software-rasterizer",       # 禁用软件光栅化，降低 CPU
        "--disable-features=VizDisplayCompositor",  # 减少视频合成开销
        "--blink-settings=imagesEnabled=false",    # 不加载图片，省内存
        "--js-flags=--max-old-space-size=384",     # 为直播播放器留出 JS 堆空间，避免 128 MiB 上限触发页面崩溃
    ]

# 浏览器 UA
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
