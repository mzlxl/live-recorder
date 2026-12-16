"""通过独立 DWS CLI 发布原始 HTML，无需钉钉 Agent。"""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit


class PublishError(ValueError):
    pass


def target():
    url = os.getenv("RECORDER_DIGEST_FOLDER_URL", "").strip()
    workspace = os.getenv("RECORDER_DIGEST_WORKSPACE", "").strip()
    if not url and not workspace:
        return None
    parsed = urlsplit(url)
    folder = re.fullmatch(r"/i/nodes/([A-Za-z0-9_-]+)", parsed.path)
    if parsed.scheme != "https" or parsed.netloc != "alidocs.dingtalk.com" or not folder or not workspace:
        raise PublishError("钉钉日报目录或文档空间配置无效")
    return url, folder[1], workspace


def command(args, cwd, action):
    env = {key: value for key, value in os.environ.items() if not key.startswith("RECORDER_")}
    if home := os.getenv("RECORDER_DIGEST_DWS_HOME"):
        env.update(HOME=home, XDG_CONFIG_HOME=str(Path(home) / ".config"),
                   XDG_DATA_HOME=str(Path(home) / ".local" / "share"), DWS_DISABLE_KEYCHAIN="1")
    binary = os.getenv("RECORDER_DIGEST_DWS", "dws")
    try:
        result = subprocess.run([binary, *args, "--format", "json"], cwd=cwd, env=env,
                                capture_output=True, text=True, encoding="utf-8", timeout=90, check=False)
        data = json.loads(result.stdout)
        if result.returncode or not isinstance(data, dict) or data.get("ok") is False:
            raise ValueError
        return data
    except FileNotFoundError as exc:
        raise PublishError("服务端未安装 DWS CLI") from exc
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise PublishError(f"钉钉{action}失败，请检查授权、目录权限及网络后重试") from exc


def matching_upload(path, url):
    listing = command(["doc", "+list", "--folder", url, "--page-all"], path.parent, "目录读取")
    if listing.get("complete") is not True or listing.get("hasMore") or listing.get("failures") or not isinstance(listing.get("nodes"), list):
        raise PublishError("钉钉目录读取不完整，无法确认是否已有同日的日报")
    matches = []
    for item in listing["nodes"]:
        if not isinstance(item, dict):
            raise PublishError("钉钉目录返回了无效的文件记录")
        name = item.get("name") or item.get("title") or ""
        extension = item.get("extension") or ""
        if name == path.stem and not extension and item.get("nodeType") == "file":
            node = node_id(item)
            if not node:
                raise PublishError("钉钉同名文件没有可回读的节点 ID")
            metadata = command(["drive", "+info", "--node", node], path.parent, "同名文件类型确认")
            details = metadata.get("data")
            if not isinstance(details, dict) or not details.get("extension"):
                raise PublishError("钉钉同名文件的扩展名无法确认")
            extension = details["extension"]
        if name == path.name or (extension == "html" and name + ".html" == path.name):
            matches.append(item)
    if len(matches) > 1:
        raise PublishError("钉钉目录内已有多个同名日报，请处理后重试")
    return matches[0] if matches else None


def node_id(item):
    value = (item.get("nodeId") or item.get("fileId")) if isinstance(item, dict) else None
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value) else None


def publish(path, target):
    url, folder, workspace = target
    existing = matching_upload(path, url)
    if existing is None:
        response = command(["drive", "+upload", "--file", path.name, "--workspace", workspace,
                            "--folder", folder, "--yes"], path.parent, "上传")
        receipt = response.get("result") or response.get("data") or response
        reported_node = node_id(receipt)
        existing = matching_upload(path, url)
        if not existing or (reported_node and reported_node != node_id(existing)):
            raise PublishError("上传结果待确认，重试时会先检查钉钉目录是否已存在同名文件")
    node = node_id(existing)
    if not node:
        raise PublishError("钉钉同名日报没有可回读的节点 ID")
    with TemporaryDirectory() as temp:
        file = Path(temp) / "remote.html"
        command(["drive", "+download", "--node", node, "--output", file.name], temp, "日报内容校验")
        if not file.is_file() or hashlib.sha256(file.read_bytes()).digest() != hashlib.sha256(path.read_bytes()).digest():
            raise PublishError("钉钉目录已有同名日报且内容不同，已保留原文件")
    return f"https://alidocs.dingtalk.com/i/nodes/{node}"
