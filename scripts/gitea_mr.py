"""Gitea 合并请求（MR，Merge Request）的小工具：自检、列出、查看、创建。

令牌与仓库地址从仓库根目录的 `.env` 读取（该文件不入库），键名：
``GITEA_TOKEN``、``GITEA_BASE_URL``（默认 http://192.168.5.78:3000）、``GITEA_REPO``
（默认 alpaca/alpaca_agent_hub）。缺失时退回同名环境变量。

只依赖标准库；任何输出都不会打印令牌本身。错误写标准错误并返回非零退出码。

用法：
    uv run python scripts/gitea_mr.py check
    uv run python scripts/gitea_mr.py list
    uv run python scripts/gitea_mr.py show 3
    uv run python scripts/gitea_mr.py create <head> --base dev --title 标题 --body 说明
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_BASE_URL = "http://192.168.5.78:3000"
DEFAULT_REPO = "alpaca/alpaca_agent_hub"


def repo_root() -> Path:
    """返回当前 git 工作区所在的仓库根目录（支持 worktree）。"""
    out = subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        text=True,
    ).strip()
    # worktree 下 git-common-dir 指向主仓库的 .git；普通仓库则是 <root>/.git。
    common = Path(out)
    return common.parent if common.name == ".git" else common


def load_settings() -> tuple[str, str, str]:
    """读 `.env` 与进程环境，返回 (base_url, repo, token)；缺令牌时报错退出。"""
    base_url = os.environ.get("GITEA_BASE_URL", DEFAULT_BASE_URL)
    repo = os.environ.get("GITEA_REPO", DEFAULT_REPO)
    token = os.environ.get("GITEA_TOKEN", "")

    env_file = repo_root() / ".env"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            value = value.strip().strip('"').strip("'")
            if key.strip() == "GITEA_BASE_URL" and value:
                base_url = value
            elif key.strip() == "GITEA_REPO" and value:
                repo = value
            elif key.strip() == "GITEA_TOKEN" and value:
                token = value

    if not token:
        raise SystemExit(f"缺少 GITEA_TOKEN：在 {env_file} 里填写，或导出同名环境变量。")
    return base_url.rstrip("/"), repo, token


def api(method: str, path: str, payload: dict | None = None) -> object:
    """调用 Gitea REST API，返回解析后的 JSON；失败时抛出带服务端信息的 RuntimeError。"""
    base_url, repo, token = load_settings()
    url = f"{base_url}/api/v1/repos/{repo}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Authorization", f"token {token}")
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        raise RuntimeError(f"{method} {path} 失败：HTTP {exc.code} {detail}") from exc
    return json.loads(body) if body else {}


def cmd_check(_args: argparse.Namespace) -> None:
    """打印仓库名、默认分支与当前令牌的权限，用于验证令牌是否可用。"""
    info = api("GET", "")
    perms = info.get("permissions", {})
    print(f"仓库：{info.get('full_name')}")
    print(f"默认分支：{info.get('default_branch')}")
    print(f"权限：pull={perms.get('pull')} push={perms.get('push')} admin={perms.get('admin')}")


def cmd_list(_args: argparse.Namespace) -> None:
    """列出处于 open 状态的合并请求。"""
    pulls = api("GET", "/pulls?state=open&limit=50")
    if not pulls:
        print("没有处于打开的合并请求。")
        return
    for pull in pulls:
        head = pull.get("head", {}).get("label", "?")
        base = pull.get("base", {}).get("label", "?")
        print(f"#{pull['number']}  {head} → {base}  {pull['title']}")


def cmd_show(args: argparse.Namespace) -> None:
    """查看单个合并请求的关键字段。"""
    pull = api("GET", f"/pulls/{args.number}")
    print(f"#{pull['number']} {pull['title']}")
    print(f"状态：{pull['state']}  可合并：{pull.get('mergeable')}")
    print(f"来源：{pull['head']['label']}  目标：{pull['base']['label']}")
    print(f"链接：{pull['html_url']}")


def cmd_create(args: argparse.Namespace) -> None:
    """向指定 base 分支创建合并请求，打印编号与网页链接。"""
    title = args.title or args.head
    payload = {"head": args.head, "base": args.base, "title": title}
    if args.body:
        payload["body"] = args.body
    pull = api("POST", "/pulls", payload)
    print(f"已创建 #{pull['number']}：{pull['head']['label']} → {pull['base']['label']}")
    print(pull["html_url"])


def main(argv: list[str] | None = None) -> int:
    """解析子命令并派发。"""
    parser = argparse.ArgumentParser(description="Gitea 合并请求小工具")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("check", help="验证令牌与仓库权限").set_defaults(func=cmd_check)
    sub.add_parser("list", help="列出打开的合并请求").set_defaults(func=cmd_list)

    show = sub.add_parser("show", help="查看单个合并请求")
    show.add_argument("number", type=int)
    show.set_defaults(func=cmd_show)

    create = sub.add_parser("create", help="创建合并请求")
    create.add_argument("head", help="来源分支名")
    create.add_argument("--base", default="dev", help="目标分支，默认 dev")
    create.add_argument("--title", default="", help="标题，默认用来源分支名")
    create.add_argument("--body", default="", help="说明正文")
    create.set_defaults(func=cmd_create)

    args = parser.parse_args(argv)
    try:
        args.func(args)
    except RuntimeError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
