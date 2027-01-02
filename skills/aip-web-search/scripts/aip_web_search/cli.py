import argparse
import json
import sys
from pathlib import Path

from . import __version__, direct, stats
from .config import KEY_PROVIDERS, PROVIDERS, load_config
from .credentials import Credentials
from .engine import SearchEngine
from .errors import SearchError, redact
from .operations import OPERATIONS


def parser():
    root = argparse.ArgumentParser(
        prog="aip-web-search",
        description="运行 aip-web-search 查看本机目录。按渠道调用，输出脱敏后的上游 JSON 或文本。",
    )
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)

    def common(command):
        command.add_argument("--json", action="store_true", help="输出结构化 JSON")
        command.add_argument("--config", type=Path, help="指定路由配置 TOML 文件")

    common(commands.add_parser("catalog", help="离线列出已接入的操作、示例和配置状态"))
    direct.register(commands)
    search = commands.add_parser("search", help="旧版兼容，默认并行搜索并整理结果")
    common(search)
    search.add_argument("query", help="搜索内容，可包含提供方支持的 site: 等语法")
    search.add_argument(
        "--provider",
        choices=("auto", *PROVIDERS),
        default="auto",
        help="默认并行搜索已配置的渠道，可能分别计费。指定一家可限定范围",
    )
    search.add_argument(
        "--query-for",
        nargs=2,
        action="append",
        metavar=("PROVIDER", "QUERY"),
        help="给自动搜索中的某家指定不同检索词，可重复使用",
    )
    search.add_argument("--kind", choices=("web", "x"), default="web", help="X 搜索由 Grok 执行")
    search.add_argument("--limit", type=int, default=5, help="每家返回的结果数上限")
    search.add_argument("--timeout", type=float, help="总请求预算，单位秒")
    search.add_argument(
        "--deepseek-content",
        action="store_true",
        help="让 DeepSeek 同时返回网页内容，输出 JSON",
    )
    search.add_argument(
        "--codex-length",
        choices=("short", "medium", "long"),
        help="设置 Codex 摘录长度并返回原文摘录，输出 JSON",
    )

    fetch = commands.add_parser("fetch", help="旧版兼容，默认换源并裁剪正文")
    common(fetch)
    fetch.add_argument("url")
    fetch.add_argument(
        "--provider",
        choices=("auto", *PROVIDERS),
        default="auto",
        help="支持读正文的来源为 kimi、deepseek、codex",
    )
    fetch.add_argument("--max-chars", type=int, default=20000)
    for operation in (search, fetch):
        operation.add_argument(
            "--raw",
            action="store_true",
            help="以 JSON 附带脱敏后的上游请求和响应，仅限本机。可能包含完整网页和查询内容",
        )
    fetch.add_argument("--timeout", type=float)

    doctor = commands.add_parser("doctor", help="离线检查凭证和官方刷新程序是否可用")
    common(doctor)
    commands.add_parser("stats", help="查看本机各渠道的累计调用统计").add_argument(
        "--json", action="store_true", help="输出结构化 JSON"
    )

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
    if result.get("operation") == "stats":
        print("渠道  操作  成功/调用  成功率  平均耗时  展示/候选链接")
        for row in result["totals"]:
            counts = f"{row['returned']}/{row['available_results']}"
            if row["operation"].startswith("direct."):
                counts = "—"
            print(
                f"{row['provider']}  {row['operation']}  {row['successes']}/{row['calls']}  "
                f"{row['success_pct']}%  {row['avg_ms']}ms  {counts}"
            )
        return
    if result.get("stats_warning"):
        print(result["stats_warning"], file=sys.stderr)
    if not result["ok"]:
        print(f"失败：{result['error']['message']}")
    elif result.get("operation") == "search":
        print("来源：" + ", ".join(a["provider"] for a in result["attempts"] if a["ok"]))
        for provider, detail in result.get("details", {}).items():
            if detail.get("answer"):
                print(f"[{provider}] {detail['answer']}")
        if result.get("answer"):
            print(result["answer"])
        for number, item in enumerate(result["results"], 1):
            print(f"{number}. [{item['provider']}] {item['title']}\n   {item['url']}")
            if item["snippet"]:
                print(f"   {item['snippet'][:300]}")
        count = result.get("available_results", 0)
        if count > len(result["results"]):
            print(f"本次有 {count} 条可用链接，显示 {len(result['results'])} 条。")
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
    argv = sys.argv[1:] if argv is None else argv
    root = parser()
    args, extra = root.parse_known_args(argv or ["catalog"])
    if extra:
        if args.command in OPERATIONS:
            name = f"{args.command} {args.operation}"
            flag = next((x.split("=")[0] for x in extra if x.startswith("--")), "")
            reason = f"未接入参数 {flag}" if flag else "位置参数多余"
            root.error(f"{name} {reason}。请查看 aip-web-search {name} --help")
        root.error("unrecognized arguments: " + " ".join(extra))
    if args.command in OPERATIONS:
        args.json = True
    records = [] if getattr(args, "raw", False) else None
    if records is not None or (
        args.command == "search" and (args.deepseek_content or args.codex_length)
    ):
        args.json = True
    try:
        if args.command == "stats":
            display(stats.summary(load_config()), args.json)
            return 0
        config = load_config(args.config)
        if args.command == "catalog":
            data = direct.catalog(config)
            if args.json:
                display(data, True)
            else:
                direct.show_catalog(data)
            return 0
        if args.command in OPERATIONS:
            result = direct.execute(config, args)
            display(result, True)
            return 1 if "error" in result else 0
        engine = SearchEngine(config, raw=records)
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
                query_for=args.query_for,
                limit=args.limit,
                kind=args.kind,
                timeout=args.timeout,
                deepseek_content=args.deepseek_content,
                codex_length=args.codex_length,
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
        if records is not None:
            result["raw"] = records
        display(result, args.json)
        return 0 if result["ok"] else 1
    except SearchError as error:
        if args.command in OPERATIONS:
            meta = {"provider": args.command, "operation": args.operation}
            display({"meta": meta, "error": error.to_dict()}, True)
            return 2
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
