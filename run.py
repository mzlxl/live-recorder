# -*- coding: utf-8 -*-
"""启动入口：python run.py"""
import argparse

import config
from app import auth

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="启动直播录制系统")
    parser.add_argument("--setup-auth", action="store_true", help="设置管理员账号和密码")
    args = parser.parse_args()
    if args.setup_auth:
        try:
            auth.setup(config.AUTH_FILE)
        except (EOFError, KeyboardInterrupt):
            parser.exit(1, "\n已取消账号设置。\n")
        except (OSError, ValueError) as exc:
            parser.exit(1, f"{exc}\n")
    else:
        import uvicorn

        uvicorn.run("app.main:app", host=config.HOST, port=config.PORT, reload=False)
