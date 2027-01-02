"""Provider-first commands. No fan-out, fallback or projection of provider data."""

import argparse
import time
from pathlib import Path

from . import stats
from .credentials import Credentials
from .engine import validate_url
from .errors import SearchError, export_part
from .operations import OPERATIONS, build_request
from .providers import Providers

_STATES = {
    "configured": "已配置",
    "refresh_required": "需续期",
    "cli_found": "已安装，登录待验证",
    "unavailable": "缺少配置或配置不可用",
}

# The field name doubles as the argparse destination and request key.
_OPTIONS = {
    "count": dict(type=int, help="count，向服务请求 1 到 50 条，实际条数由服务决定"),
    "need_content": dict(action="store_true", help="need_content=true，请求附带收录内容"),
    "ori_question": dict(help="ori_question，补充公开的原始问题"),
    "search_mode": dict(choices=["links"], help="search_mode，见 Kimi Code 2.11.1"),
    "response_length": dict(
        choices=["short", "medium", "long"], help="commands.response_length，指定返回长度"
    ),
    "domains": dict(action="append", metavar="DOMAIN", help="domains，限定域名，可重复"),
    "recency": dict(type=int, help="recency，最近多少天"),
    "lineno": dict(type=int, help="lineno，定位到指定行附近"),
    "pattern": dict(help="pattern，要在页面内查找的文字"),
    "max_output_tokens": dict(type=int, help="max_output_tokens，限制模型输出预算"),
}


def register(commands):
    for provider, operations in OPERATIONS.items():
        group = commands.add_parser(provider, help=" / ".join(operations))
        actions = group.add_subparsers(dest="operation", required=True)
        for name, spec in operations.items():
            route = f"POST {spec.endpoint}" if spec.endpoint else "本机官方 agy CLI"
            example = f"aip-web-search {provider} {name} {spec.example}"
            action = actions.add_parser(
                name,
                help=spec.summary,
                description=f"{spec.summary}。{route}",
                allow_abbrev=False,
                formatter_class=argparse.RawDescriptionHelpFormatter,
                epilog=(
                    f"示例  {example}\n查看  {spec.output}\n"
                    "用 --dry-run 核对请求。参数出处见技能目录 references/architecture.md。"
                ),
            )
            key = f"commands.{name}[].{spec.field}" if provider == "codex" else spec.field
            action.add_argument("value", metavar="URL" if spec.reads_url else "QUERY", help=key)
            for key in spec.options:
                if key == "pattern":
                    action.add_argument(key, **_OPTIONS[key])
                else:
                    flag = "--domain" if key == "domains" else "--" + key.replace("_", "-")
                    action.add_argument(flag, dest=key, default=None, **_OPTIONS[key])
            action.add_argument("--dry-run", action="store_true", help="只预览请求，不鉴权或发送")
            action.add_argument("--timeout", type=float, help="本机超时秒数，1 到 300")
            action.add_argument("--config", type=Path, help="指定本机 TOML 配置")


def catalog(config):
    credentials = Credentials(config)
    rows = []
    for provider, operations in OPERATIONS.items():
        info = credentials.describe("google" if provider == "agy" else provider)
        for name, spec in operations.items():
            rows.append(
                {
                    "provider": provider,
                    "operation": name,
                    "state": info["state"],
                    "input": spec.arguments,
                    "summary": spec.summary,
                    "example": f"aip-web-search {provider} {name} {spec.example}",
                    "output": spec.output,
                }
            )
    return {"network_checked": False, "operations": rows}


def show_catalog(data):
    print("用法  aip-web-search <渠道> <操作> --help  查看参数和示例")
    print("预览  aip-web-search deepseek search 'RFC 9309' --count 3 --dry-run")
    print("每次选一项。以下是本机接入范围和配置状态，未联网验证权限与额度。")
    for row in data["operations"]:
        action = f"{row['provider']} {row['operation']} {row['input']}"
        print(f"  {action:29}  {row['summary']}（{_STATES[row['state']]}）")


def prepare(config, args):
    provider, operation = args.command, args.operation
    spec = OPERATIONS[provider][operation]
    timeout = args.timeout if args.timeout is not None else config.timeout
    if not 1 <= timeout <= 300:
        raise SearchError("invalid_timeout", "超时必须在 1 到 300 秒之间")
    value = args.value
    if spec.reads_url:
        validate_url(value)
        if provider == "deepseek" and len(value) > 8192:
            raise SearchError("invalid_url", "DeepSeek 的 URL 最长 8192 个字符")
    elif not value.strip() or "\x00" in value:
        raise SearchError("invalid_query", "请提供非空查询")
    options = {k: vars(args)[k] for k in spec.options if vars(args)[k] is not None}
    if provider == "deepseek" and operation == "search":
        if not 1 <= options.get("count", 1) <= 50:
            raise SearchError("invalid_count", "--count 必须在 1 到 50 之间")
        question = options.get("ori_question", value)
        if len(value) > 10000 or not question.strip() or len(question) > 10000:
            raise SearchError("invalid_query", "query 和 ori_question 须为 1 到 10000 个字符")
    for key in ("recency", "lineno", "max_output_tokens"):
        if key in options and options[key] < (0 if key == "lineno" else 1):
            raise SearchError("invalid_parameter", f"请检查 {key} 的数值范围")
    if "pattern" in options and not options["pattern"].strip():
        raise SearchError("invalid_parameter", "查找文字不能为空")
    if any(not d.strip() for d in options.get("domains", [])):
        raise SearchError("invalid_parameter", "--domain 不能为空")
    body = build_request(config, provider, operation, value, timeout=timeout, **options)
    return body, timeout


def execute(config, args):
    provider, operation = args.command, args.operation
    spec = OPERATIONS[provider][operation]
    body, timeout = prepare(config, args)
    meta = {"provider": provider, "operation": operation, "timeout": timeout}
    result = {"meta": meta}
    if spec.endpoint:
        meta.update(transport="http", method="POST", endpoint=spec.endpoint)
        if spec.markdown:
            meta["accept"] = "text/markdown"
    else:
        meta.update(transport="agy", filtered="仅保留 search_web 和最终结果的业务字段")
    if args.dry_run:
        meta.update(dry_run=True, request=export_part(meta, "request", body))
        return result

    exchanges = []
    client = Providers(config, Credentials(config), raw=exchanges)
    start = time.monotonic()
    try:
        data = client.send(provider, operation, body, timeout)
        if isinstance(data, dict):
            if provider == "minimax" and "base_resp" in data:
                client.check_minimax(data)
            if data.get("error") or (provider == "grok" and data.get("status") == "failed"):
                raise SearchError("upstream_error", "服务返回错误，详见 response")
    except SearchError as error:
        result["error"] = error.to_dict()
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
        result["error"] = {"code": "local_error", "message": "请检查本机配置和客户端"}
    meta["elapsed_ms"] = round((time.monotonic() - start) * 1000)
    if exchanges:
        _attach(result, exchanges)
    attempt = {"provider": provider, "ok": "error" not in result, "elapsed_ms": meta["elapsed_ms"]}
    if not stats.record(config, f"direct.{operation}", [attempt]):
        meta["stats_warning"] = "本次统计写入失败"
    return result


def _attach(result, exchanges):
    meta = result["meta"]
    last = exchanges[-1]
    if "redacted" in last:
        meta["redacted"] = last["redacted"]
    if last["transport"] == "agy":
        meta["request"] = last["request"]
        if "exit_code" in last:
            meta["exit_code"] = last["exit_code"]
        events = {"search_web": last["search_web"]}
        if "response" in last:
            events["result"] = last["response"]
        result["response"] = events
        return

    if "request" in last:
        meta["request"] = last["request"]["body"]
    if "status" in last:
        meta["http_status"] = last["status"]
    if "content_type" in last:
        meta["content_type"] = last["content_type"]
    if len(exchanges) > 1:
        meta["http_attempts"] = [item.get("status") for item in exchanges]
    if "response" in last:
        result["response"] = last["response"]
    elif "status" in last:
        meta["response_omitted"] = True
