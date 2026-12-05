"""从用户在专用浏览器中的斗鱼登录会话同步录制 Cookie。"""

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

from DMR.LiveAPI.douyu import DOUYU_DEFAULT_COOKIES, DOUYU_WEB_DOMAIN


DOUYU_SITE = f"https://{DOUYU_WEB_DOMAIN}/"
PROFILE_DIR = Path(".login_info/.douyu_browser")


def sync_cookies(context, output: Path) -> tuple[bool, bool]:
    """同步一次，返回是否有登录 Cookie，及文件是否已更新。"""
    now = time.time()
    cookies = {
        cookie["name"]: cookie["value"]
        for cookie in context.cookies(DOUYU_SITE)
        if cookie["expires"] == -1 or cookie["expires"] > now
    }
    logged_in = bool(
        cookies.get("acf_uid") not in (None, "", "0")
        and (cookies.get("acf_auth") or cookies.get("dy_auth"))
    )
    if not logged_in:
        cookies = {}

    try:
        current = json.loads(output.read_text(encoding="utf-8"))
    except FileNotFoundError:
        current = {}
    except ValueError:
        current = None
    if current == cookies:
        return logged_in, False

    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(
        dir=output.parent, prefix=".douyu-cookies-", suffix=".json",
        mode="w", encoding="utf-8", delete=False,
    )
    temp_path = Path(temp.name)
    try:
        with temp:
            json.dump(cookies, temp, sort_keys=True)
            temp.write("\n")
        os.replace(temp_path, output)
    finally:
        temp_path.unlink(missing_ok=True)
    return logged_in, True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=Path(DOUYU_DEFAULT_COOKIES),
        help=f"录制任务使用的 Cookie 文件（默认 {DOUYU_DEFAULT_COOKIES}）",
    )
    parser.add_argument("--interval", type=int, default=30, help="同步间隔秒数（默认 30）")
    args = parser.parse_args()
    if args.interval <= 0:
        parser.error("--interval 必须大于 0")

    try:
        from playwright.sync_api import Error, sync_playwright
    except ModuleNotFoundError:
        print("需先运行 python -m pip install playwright 和 python -m playwright install chromium。",
              file=sys.stderr)
        return 1

    try:
        PROFILE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(PROFILE_DIR, headless=False)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(DOUYU_SITE, wait_until="domcontentloaded")
                print("请在打开的斗鱼页面正常登录。关闭浏览器或按 Ctrl+C 停止同步。", flush=True)
                previous_login = None
                file_error = False
                while context.pages:
                    try:
                        logged_in, updated = sync_cookies(context, args.output)
                    except OSError as exc:
                        if not file_error:
                            print(f"无法更新斗鱼 Cookie 文件（{exc.strerror or type(exc).__name__}）。"
                                  "请检查输出目录权限及文件占用情况，下次同步将重试。",
                                  file=sys.stderr, flush=True)
                        file_error = True
                    else:
                        file_error = False
                        if logged_in and updated:
                            print("已更新斗鱼录制 Cookie。", flush=True)
                        elif logged_in and previous_login is None:
                            print("斗鱼录制 Cookie 已是最新。", flush=True)
                        if not logged_in and (updated or previous_login is not False):
                            print("当前没有有效的斗鱼登录 Cookie。请在浏览器登录或重新登录。", flush=True)
                        previous_login = logged_in
                    time.sleep(args.interval)
            finally:
                context.close()
    except KeyboardInterrupt:
        return 0
    except OSError:
        print("无法创建斗鱼专用浏览器目录，请检查 .login_info 的写入权限。", file=sys.stderr)
        return 1
    except Error:
        print("斗鱼专用浏览器已断开或无法启动。请检查 Chromium 安装、网络及专用目录是否被占用。",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
