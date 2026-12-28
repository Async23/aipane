import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .config import KEY_PROVIDERS, PROVIDERS, load_config
from .credentials import Credentials
from .engine import SearchEngine
from .errors import SearchError, redact


def parser():
    root = argparse.ArgumentParser(
        prog="agent-search", description="统一使用本机 Agent 凭证进行网页搜索与抓取"
    )
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)

    def common(command):
        command.add_argument("--json", action="store_true", help="输出结构化 JSON")
        command.add_argument("--config", type=Path, help="指定路由配置 TOML 文件")

    search = commands.add_parser("search", help="搜索网页或 X 内容")
    common(search)
    search.add_argument("query", help="搜索内容，可包含提供方支持的 site: 等语法")
    search.add_argument(
        "--provider",
        choices=("auto", *PROVIDERS),
        default="auto",
        help="minimax 使用 M Plan 订阅 Key，google 由本机 Antigravity CLI 执行",
    )
    search.add_argument("--kind", choices=("web", "x"), default="web", help="X 搜索由 Grok 执行")
    search.add_argument("--limit", type=int, default=5)
    search.add_argument("--timeout", type=float, help="总请求预算，单位秒")

    fetch = commands.add_parser("fetch", help="提取公网网页正文")
    common(fetch)
    fetch.add_argument("url")
    fetch.add_argument(
        "--provider",
        choices=("auto", *PROVIDERS),
        default="auto",
        help="支持读正文的来源为 kimi、deepseek、codex",
    )
    fetch.add_argument("--max-chars", type=int, default=20000)
    fetch.add_argument("--timeout", type=float)

    doctor = commands.add_parser("doctor", help="离线检查凭证和官方刷新程序是否可用")
    common(doctor)

    mcp = commands.add_parser("mcp", help="提供共用搜索核心的 MCP 工具（需要 mcp extra）")
    mcp.add_argument("--config", type=Path, help="指定路由配置 TOML 文件")
    mcp.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    mcp.add_argument("--host", default="127.0.0.1", help="HTTP 监听 IP，使用回环或私网 IPv4")
    mcp.add_argument(
        "--allowed-host", action="append", default=[], help="允许的 HTTP Host，例如 search:*"
    )
    mcp.add_argument("--port", type=int, default=9019)
    mcp.add_argument("--token-file", type=Path, help="HTTP 共享凭证文件，默认配置目录的 mcp-token")

    credentials = commands.add_parser("credentials", help="管理本工具的 API Key")
    nested = credentials.add_subparsers(dest="credential_command", required=True)
    setter = nested.add_parser("set", help="从标准输入保存 API Key，文件权限为 0600")
    common(setter)
    setter.add_argument("provider", choices=KEY_PROVIDERS)
    setter.add_argument(
        "--stdin", action="store_true", required=True, help="从标准输入读取一行密钥"
    )
    return root


def display(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False))
        return
    if result.get("operation") == "doctor":
        print("离线检查；凭证是否被远端接受需实际请求验证。")
        for item in result["providers"]:
            suffix = item.get("credential_source", item.get("error", {}).get("message", ""))
            print(f"{item['provider']}: {item['state']}  {suffix}")
        return
    if not result["ok"]:
        print(f"失败：{result['error']['message']}")
    elif result.get("operation") == "search":
        print(f"来源：{result['provider']}")
        if result.get("answer"):
            print(result["answer"])
        for number, item in enumerate(result["results"], 1):
            print(f"{number}. {item['title']}\n   {item['url']}")
            if item["snippet"]:
                print(f"   {item['snippet'][:300]}")
    elif result.get("operation") == "fetch":
        print(f"来源：{result['provider']}  {result['url']}")
        print(result["content"])
        if result["truncated"]:
            print(f"\n正文已截断，原文共 {result['content_length']} 字符。")
    else:
        print(result.get("message", "操作完成"))
    for item in result.get("attempts", []):
        if not item["ok"]:
            print(f"尝试 {item['provider']}：{item['error']['message']}")


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        config = load_config(args.config)
        engine = SearchEngine(config)
        if args.command == "mcp":
            try:
                from .mcp_server import serve
            except ImportError:
                raise SearchError(
                    "missing_dependency",
                    'MCP 需要额外依赖，请使用 uv tool install --editable ".[mcp]"',
                ) from None
            serve(engine, args)
            return 0
        if args.command == "doctor":
            result = engine.doctor()
        elif args.command == "search":
            result = engine.search(
                args.query,
                provider=args.provider,
                limit=args.limit,
                kind=args.kind,
                timeout=args.timeout,
            )
        elif args.command == "fetch":
            result = engine.fetch(
                args.url, provider=args.provider, max_chars=args.max_chars, timeout=args.timeout
            )
        else:
            Credentials(config).set_key(args.provider, sys.stdin.readline())
            result = {
                "schema_version": 1,
                "ok": True,
                "operation": "credentials_set",
                "provider": args.provider,
                "path": str(config.credentials_file),
                "message": "API Key 已保存到用户目录。",
            }
        display(result, args.json)
        return 0 if result["ok"] else 1
    except SearchError as error:
        display(
            {"schema_version": 1, "ok": False, "error": error.to_dict()},
            getattr(args, "json", False),
        )
        return 2
    except (OSError, ValueError):
        display(
            {
                "schema_version": 1,
                "ok": False,
                "error": {
                    "code": "local_error",
                    "message": "本地配置或客户端执行失败，请运行 doctor 检查",
                },
            },
            getattr(args, "json", False),
        )
        return 2
    except KeyboardInterrupt:
        print(redact("操作已取消"), file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
