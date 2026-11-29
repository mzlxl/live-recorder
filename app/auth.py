"""管理员凭据的初始化、保存和校验，仅依赖 Python 标准库。"""
import getpass
import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
from pathlib import Path


def password_digest(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 600_000)


def load_credentials(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        username = data["username"]
        salt = bytes.fromhex(data["salt"])
        digest = bytes.fromhex(data["password_hash"])
        if not isinstance(username, str) or not 1 <= len(username) <= 64:
            raise ValueError
        if len(salt) != 16 or len(digest) != 32:
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError):
        raise RuntimeError(f"无法读取有效的认证配置 {path}，请运行 python run.py --setup-auth。") from None
    return username, salt, digest


def save_credentials(path, username, password):
    salt = secrets.token_bytes(16)
    data = {
        "username": username,
        "salt": salt.hex(),
        "password_hash": password_digest(password, salt).hex(),
    }
    output = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            json.dump(data, output, ensure_ascii=False)
            output.write("\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def setup(path):
    if not sys.stdin.isatty():
        raise ValueError("请在交互式终端设置管理员账号。")
    if path.exists():
        answer = input("认证配置已存在。替换管理员账号或密码？[y/N] ").strip().lower()
        if answer not in {"y", "yes"}:
            raise ValueError("已取消设置，现有认证配置未修改。")
    username = input("管理员用户名 [admin]：").strip() or "admin"
    if len(username) > 64:
        raise ValueError("用户名最多 64 个字符。")
    password = getpass.getpass("密码（至少 10 个字符）：")
    if not 10 <= len(password) <= 256:
        raise ValueError("密码须为 10–256 个字符。")
    if password != getpass.getpass("确认密码："):
        raise ValueError("两次输入的密码不一致。")
    save_credentials(path, username, password)
    print(f"认证配置已保存到 {path}。")


def valid_login(credentials, username, password):
    expected_username, salt, digest = credentials
    return hmac.compare_digest(password_digest(password, salt), digest) and username == expected_username
