"""Project a private, credential-free model inventory into native c/p/m files.

Only explicitly enrolled models are updated. Operator-owned options, unrelated
models, authentication and defaults are retained. The existing compaction
store remains authoritative after a window has been initialized.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from collections.abc import Mapping
from contextlib import nullcontext
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import urlsplit

import compaction_sync as cs
import model_config as cfg

LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
API_TYPES = ("openai-completions", "openai-responses", "anthropic-messages", "google-generative-ai")


def _json(path: Path) -> dict:
    return cs._read_json_dict_strict(path) or {}


def _local_url(value: str) -> str:
    parts = urlsplit(value)
    if (parts.hostname not in ("localhost", "127.0.0.1", "::1") or parts.scheme != "http"
            or parts.username is not None or parts.password is not None or parts.query or parts.fragment):
        raise ValueError("只允许无凭证的本机 HTTP 网关")
    return value.rstrip("/")


def _route_key(provider: str) -> str:
    if not cfg.safe_id(provider) or not re.fullmatch(r"[a-zA-Z0-9_-]+", provider):
        raise ValueError("无效的本机提供方标识")
    return "aipane-" + provider


def key_variable(provider: str) -> str:
    return "AIPANE_MCODE_" + _route_key(provider)[7:].replace("-", "_").upper() + "_KEY"


def key_reference(provider: str) -> str:
    return "$" + "{" + key_variable(provider) + "}"


def pi_key(paths: cs.CompactionPaths, provider: str, route: dict) -> str:
    """Read a literal local Pi credential; never execute shell/key references."""
    pi = _json(paths.pi_models_path).get("providers", {}).get(provider) or {}
    if _local_url(pi.get("baseUrl", "")) != _local_url(route["base_url"]):
        raise ValueError(f"{provider} 地址与清单不符，拒绝复用认证")
    auth = _json(paths.pi_agent_dir / "auth.json").get(provider, {})
    value = auth.get("key") if auth.get("type") == "api_key" else pi.get("apiKey")
    if not isinstance(value, str) or not value or value.startswith(("!", "$")):
        raise ValueError(f"{provider} 缺少可用的本机 Pi API Key")
    return value


def gateway_models(paths: cs.CompactionPaths, provider: str, route: dict) -> dict[str, dict]:
    """Explicit discovery only. Never follow redirects or forward auth off-host."""
    url = urlsplit(_local_url(route["base_url"]))
    conn = HTTPConnection(url.hostname, url.port, timeout=4)
    try:
        endpoint = url.path.rstrip("/").removesuffix("/v1") + "/muse-code/models"
        conn.request("GET", endpoint, headers={"Authorization": "Bearer " + pi_key(paths, provider, route)})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"{provider} 模型目录返回 HTTP {response.status}")
        body = json.load(response)
    finally:
        conn.close()
    models = {}
    rows = body.get("data", [])
    blocked = {row.get("id") for row in rows if "antigravity" in str(row.get("owned_by", "")).casefold()}
    for row in rows:
        mid = row.get("id")
        info = (row.get("metadata") or {}).get("muse-code")
        if (cfg.safe_id(mid) and mid not in blocked
                and isinstance(info, dict) and not info.get("is_hidden") and info.get("tool_call") is not False):
            models[mid] = info
    return models


def _efforts(level_map: dict) -> list[str]:
    return list(dict.fromkeys(x for x in level_map.values() if x in LEVELS))


def _initial_inventory(paths: cs.CompactionPaths, selected: list[str], online: bool) -> dict:
    """Seed from Pi's enabled, locally routed entries and Claude's matching labels."""
    pi = _json(paths.pi_models_path).get("providers", {})
    prefs = _json(paths.pi_settings_path)
    enabled = prefs.get("enabledModels")
    claude = _json(paths.claude_routing_path).get("models", {})
    inventory: dict = {"version": 1, "providers": {}, "models": []}
    for provider in selected:
        src = pi.get(provider)
        if not src or src.get("api") not in API_TYPES:
            raise ValueError(f"未找到兼容的 Pi 提供方 {provider}")
        _route_key(provider)
        route = {"base_url": _local_url(src["baseUrl"]), "api": src["api"],
                 "name": src.get("name") or provider}
        if src.get("compat", {}).get("supportsDeveloperRole") is False:
            route["supports_developer_role"] = False
        inventory["providers"][provider] = route
        upstream = gateway_models(paths, provider, route) if online and provider == selected[0] else None
        for item in src.get("models", []):
            mid = item["id"]
            if not cfg.safe_id(mid) or (isinstance(enabled, list) and f"{provider}/{mid}" not in enabled):
                continue
            if upstream is not None and mid not in upstream:
                raise ValueError(f"网关未列出可用模型 {mid}，请核查后再导入")
            remote = (upstream or {}).get(mid, {})
            cm = claude.get(mid) or {}
            ctx = cm.get("context_tokens", item["contextWindow"])
            out = min(item["maxTokens"], remote.get("limit", {}).get("output") or item["maxTokens"])
            row = {
                "provider": provider, "id": mid, "name": item.get("name") or mid,
                "context": ctx, "output": out, "input": item.get("input") or ["text"],
                "reasoning": bool(item.get("reasoning")), "targets": "cpm" if cm else "pm",
            }
            if cm.get("provider"):
                row["claude_provider"] = cm["provider"]
            if cm.get("label") and cm["label"] != row["name"]:
                row["claude_label"] = cm["label"]
            if cm.get("billing_source"):
                row["billing"] = cm["billing_source"]
            if item["contextWindow"] != ctx:
                row["pi_context"] = item["contextWindow"]
            if item["maxTokens"] != out:
                row["pi_output"] = item["maxTokens"]
            if "thinkingLevelMap" in item:
                row["thinking"] = item["thinkingLevelMap"]
            if "effort_levels" in cm:
                row["claude_efforts"] = cm["effort_levels"]
            if effort := prefs.get("modelThinkingLevels", {}).get(f"{provider}/{mid}"):
                row["effort"] = effort
            inventory["models"].append(row)
    return inventory


def _gateway_entry(args: argparse.Namespace, info: dict) -> dict:
    limit = info.get("limit") or {}
    effort = (info.get("options") or {}).get("reasoningEffort")
    levels = [variant.get("reasoningEffort") for variant in (info.get("variants") or {}).values()]
    ctx = args.context or limit.get("context")
    out = args.output or limit.get("output")
    if not ctx or not out:
        raise ValueError("网关缺少模型容量，请指定 --context / --output")
    row = {"id": args.model, "provider": args.provider, "targets": args.targets,
           "name": args.name or info.get("name") or args.model,
           "context": ctx, "output": out, "reasoning": bool(info.get("reasoning")),
           "input": [x for x in ("text", "image") if x in (info.get("modalities") or {}).get("input", ["text"])]}
    if levels:
        row["thinking"] = {x: x if x in levels else None for x in LEVELS}
    if effort in LEVELS:
        row["effort"] = effort
    if args.billing:
        row["billing"] = args.billing
    if args.compact:
        row["initial_compact"] = args.compact
    return row


def validate(inventory: dict) -> None:
    if (inventory.get("version") != 1 or not isinstance(inventory.get("models"), list)
            or not inventory["models"] or not isinstance(inventory.get("providers"), dict)):
        raise ValueError("需要非空的 v1 模型清单")
    seen, claude, variables = set(), set(), set()
    for provider, route in inventory["providers"].items():
        var = key_variable(provider)
        if var in variables:
            raise ValueError(f"{provider} 的认证变量名重复")
        variables.add(var)
        _local_url(route["base_url"])
        if route["api"] not in API_TYPES:
            raise ValueError("不支持的提供方协议")
    for row in inventory["models"]:
        mid, provider = row["id"], row["provider"]
        if not cfg.safe_id(mid) or provider not in inventory["providers"]:
            raise ValueError("请核对模型 ID 和提供方，不能导入 Antigravity 路线")
        targets = row.get("targets", "cpm")
        if not isinstance(targets, str) or not targets or set(targets) - set("cpm"):
            raise ValueError(f"{mid} 的目标只能包含 c、p、m")
        if (provider, mid) in seen or ("c" in targets and mid in claude):
            raise ValueError(f"模型标识冲突 {provider}/{mid}")
        seen.add((provider, mid))
        if "c" in targets:
            claude.add(mid)
        for field in ("context", "output", "pi_context", "pi_output", "initial_compact"):
            if field in row and (type(row[field]) is not int or row[field] <= 0):
                raise ValueError(f"{mid} 的 {field} 必须是正整数")
        if not isinstance(row.get("name"), str) or not row["name"].strip() or not row.get("context") or not row.get("output"):
            raise ValueError(f"{mid} 缺少名称或上下文、输出上限")
        if row["output"] > row["context"] or row.get("pi_output", row["output"]) > row.get("pi_context", row["context"]):
            raise ValueError(f"{mid} 的输出上限超过上下文")
        if not isinstance(row.get("reasoning", False), bool):
            raise TypeError(f"{mid} 的 reasoning 必须是布尔值")
        inputs = row.get("input", ["text"])
        if not isinstance(inputs, list) or "text" not in inputs or any(x not in ("text", "image") for x in inputs):
            raise ValueError(f"{mid} 的 input 必须为 text 或 text 和 image 的数组")
        for field in ("billing", "claude_label", "claude_provider"):
            if field in row and (not isinstance(row[field], str) or not row[field].strip()):
                raise ValueError(f"{mid} 的 {field} 必须是非空字符串")
        levels = row.get("claude_efforts", [])
        if not isinstance(levels, list) or any(x not in LEVELS for x in levels):
            raise ValueError(f"{mid} 的 claude_efforts 无效")
        if row.get("effort", "off") not in LEVELS:
            raise ValueError(f"{mid} 的思考强度无效")
        if not isinstance(row.get("thinking", {}), dict) or any(
            k not in LEVELS or v not in (*LEVELS, None, "none") for k, v in row.get("thinking", {}).items()
        ):
            raise ValueError(f"{mid} 的思考档位映射无效")


def _update_claude(row: dict, window: int, settings: dict, routing: dict) -> None:
    mid, ctx = row["id"], row["context"]
    label = row.get("claude_label", row["name"])
    route = routing.setdefault("models", {}).setdefault(mid, {})
    previous_context = route.get("context_tokens")
    route.update(label=label, context_tokens=ctx)
    if window >= cs.CLAUDE_MIN_COMPACT_WINDOW:
        route["auto_compact_window"] = window
    if row.get("claude_provider"):
        if row["claude_provider"] not in routing.get("providers", {}):
            raise ValueError(f"{mid} 的 Claude 路线不存在")
        route["provider"] = row["claude_provider"]
    if row.get("billing"):
        route["billing_source"] = row["billing"]
    if "claude_efforts" in row:
        route["effort_levels"] = row["claude_efforts"]
    if window >= cs.CLAUDE_MIN_COMPACT_WINDOW:
        settings.setdefault("modelSettings", {}).setdefault(mid, {})["autoCompactWindow"] = window
    allowed = settings.get("availableModels")
    if isinstance(allowed, list) and mid not in allowed:
        allowed.append(mid)
    options = settings.setdefault("modelPicker", {}).setdefault("options", [])
    item = next((o for o in options if o.get("model") == mid), None)
    if item is None:
        item = {"model": mid}
        options.append(item)
    item["label"] = label
    if not item.get("description"):
        item["description"] = f"上下文 {cs.format_window_label(ctx)} · 压缩窗口 {cs.format_window_label(window)}"
    else:
        text = cs._update_description_compact_label(item["description"], window)
        if previous_context != ctx:
            text = re.sub(r"(上下文[\s:：]+)\d+(?:\.\d+)?(?:[KkMm]i?)?(?=$|[\s·|）)])",
                          lambda m: m[1] + cs.format_window_label(ctx), text)
        item["description"] = text


def _update_pi(row: dict, window: int, prefs: dict, models: dict) -> None:
    pid, mid = row["provider"], row["id"]
    full = f"{pid}/{mid}"
    ctx = row.get("pi_context", row["context"])
    catalog = models["providers"][pid].setdefault("models", [])
    model = next((m for m in catalog if m.get("id") == mid), None)
    if model is None:
        model = {"id": mid}
        catalog.append(model)
    model.update(name=row["name"], contextWindow=ctx, maxTokens=row.get("pi_output", row["output"]),
                 reasoning=row.get("reasoning", False), input=row.get("input", ["text"]))
    if "thinking" in row:
        model["thinkingLevelMap"] = row["thinking"]
    if isinstance(prefs.get("enabledModels"), list) and full not in prefs["enabledModels"]:
        prefs["enabledModels"].append(full)
    if row.get("effort"):
        prefs.setdefault("modelThinkingLevels", {}).setdefault(full, row["effort"])
    overrides = prefs.setdefault("compaction", {}).setdefault("modelOverrides", {})
    overrides.setdefault(full, {})["reserveTokens"] = ctx - window


def _update_mcode(row: dict, source: dict, custom: dict) -> None:
    pid, mid = row["provider"], row["id"]
    key = _route_key(pid)
    ref = key_reference(pid)
    if key in custom:
        opts = custom[key].get("options") or {}
        if opts.get("apiKey") != ref or opts.get("baseURL") != source["base_url"]:
            raise ValueError(f"MCode 已有同名提供方 {key}，不会覆盖认证或地址")
    dest = custom.setdefault(key, {"options": {"apiKey": ref, "baseURL": source["base_url"]}})
    dest.update(name=source.get("name", pid), api=source["api"])
    model = dest.setdefault("models", {}).setdefault(mid, {})
    model.update(name=row["name"], reasoning=bool(row.get("reasoning")), tool_call=True)
    model.setdefault("limit", {}).update(context=row["context"], output=row["output"])
    model.setdefault("capabilities", {})["support_image"] = "image" in row.get("input", [])
    if "supports_developer_role" in source:
        model.setdefault("compat", {})["supportsDeveloperRole"] = source["supports_developer_role"]
    efforts = _efforts(row.get("thinking", {}))
    if efforts and model["reasoning"]:
        thinking = model.setdefault("thinking", {})
        thinking["effortOptions"] = efforts
        if row.get("effort") in efforts:
            thinking["defaultEffort"] = row["effort"]
        elif thinking.get("defaultEffort") not in efforts:
            thinking.pop("defaultEffort", None)
    elif "thinking" in row or not model["reasoning"]:
        thinking = model.get("thinking", {})
        thinking.pop("effortOptions", None)
        thinking.pop("defaultEffort", None)
        if not thinking:
            model.pop("thinking", None)


def _mcode_yaml(text: str, data: dict, path: Path) -> str:
    """Replace only the top-level custom_provider subtree. Verify a semantic round trip."""
    import yaml

    block = yaml.safe_dump({"custom_provider": data["custom_provider"]}, sort_keys=False,
                           allow_unicode=True, width=120)
    node = yaml.compose(text, Loader=yaml.SafeLoader)
    fields = node.value if node is not None else []
    for index, (key, _) in enumerate(fields):
        if key.value == "custom_provider":
            stop = fields[index + 1][0].start_mark.index if index + 1 < len(fields) else len(text)
            result = text[:key.start_mark.index] + block + text[stop:]
            break
    else:
        result = (text.rstrip("\n") + "\n" if text else "") + block
    if cfg.safe_yaml(result, path) != data:
        raise ValueError("MiniMax Code 配置无法无损回读，已中止")
    return result


def project(paths: cs.CompactionPaths, inventory: dict, files: dict[Path, dict], mpath: Path) -> None:
    """Compose all changes in memory before acquiring a single write target."""
    validate(inventory)
    pi = files[paths.pi_models_path]
    prefs = files[paths.pi_settings_path]
    settings = files[paths.claude_settings_path]
    routing = files[paths.claude_routing_path]
    store = files[paths.store_path]
    if any(set(row.get("targets", "cpm")) & {"c", "p"} for row in inventory["models"]):
        store.setdefault("version", 1)
        store.setdefault("models", {})
        cs._validate_store_payload(store, paths.store_path)
    windows = store.get("models", {})
    for row in inventory["models"]:
        pid, mid = row["provider"], row["id"]
        source = inventory["providers"][pid]
        targets = row.get("targets", "cpm")
        pi_source = pi.get("providers", {}).get(pid, {})
        if (_local_url(pi_source.get("baseUrl", "")) != source["base_url"]
                or pi_source.get("api") != source["api"]):
            raise ValueError(f"Pi 提供方 {pid} 的协议或地址发生变化，请核实清单")
        if "m" in targets:
            _update_mcode(row, source, files[mpath].setdefault("custom_provider", {}))
        if "c" not in targets and "p" not in targets:
            continue
        ctx = row["context"]
        pctx = row.get("pi_context", ctx)
        ceiling = min(ctx, pctx)
        base = row.get("initial_compact", min(ceiling - 1, max(1, int(ceiling * 0.95))))
        prior = (routing.get("models", {}).get(mid) or {}).get("auto_compact_window")
        window = windows.setdefault(mid, prior or base)
        exact = store.get("pi_models", {}).get(f"{pid}/{mid}", window)
        if not (0 < window <= ctx and 0 < exact <= pctx):
            raise ValueError(f"{mid} 压缩窗口超过模型容量")
        if "c" in targets:
            _update_claude(row, window, settings, routing)
        if "p" in targets:
            _update_pi(row, exact, prefs, pi)


def run(args: argparse.Namespace, env: Mapping[str, str]) -> int:
    paths = cs.resolve_paths(env=env)
    home = Path(env.get("HOME") or Path.home())
    mpath = cfg.mcode_path(env, home)
    manifest = cfg.registry_path(env, home)
    targets = [manifest, paths.claude_settings_path, paths.claude_routing_path, paths.pi_models_path,
               paths.pi_settings_path, paths.store_path, mpath]
    if len({p.resolve() for p in targets}) != len(targets):
        raise ValueError("模型配置目标路径发生重合")
    readonly = args.command == "check" or args.dry_run
    with nullcontext() if readonly else cs._proper_lock_dirs(targets, remove_legacy_files=False):
        signatures = {p: cs._stat_signature(cs._resolve_write_target(p)) for p in targets}
        original = {p: _json(p) for p in targets if p != mpath}
        mtext = mpath.read_text(encoding="utf-8") if mpath.exists() else ""
        original[mpath] = cfg.mcode_config(mtext, mpath)
        files = copy.deepcopy(original)
        if args.command == "init":
            if signatures[manifest][0]:
                raise ValueError("模型清单已存在，使用 check 或 sync")
            files[manifest] = _initial_inventory(paths, args.provider or ["aiproxy"], args.gateway)
            validate(files[manifest])
        else:
            inventory = files[manifest]
            validate(inventory)
            if args.command == "add":
                source = inventory["providers"].get(args.provider)
                if not source:
                    raise ValueError("请先在清单中登记此提供方")
                remote = gateway_models(paths, args.provider, source).get(args.model)
                if not remote:
                    raise ValueError("网关未列出此可用模型")
                row = _gateway_entry(args, remote)
                old = next((r for r in inventory["models"] if
                            (r["provider"], r["id"]) == (args.provider, args.model)), None)
                if old is None:
                    inventory["models"].append(row)
                elif old != row:
                    raise ValueError("该模型已登记，修改清单后使用 sync")
            if args.command == "check" and args.gateway:
                provider = args.provider
                remote = gateway_models(paths, provider, inventory["providers"][provider])
                missing = [m["id"] for m in inventory["models"]
                           if m["provider"] == provider and m["id"] not in remote]
                if missing:
                    raise ValueError("网关未列出可用模型 " + ", ".join(missing))
            project(paths, inventory, files, mpath)

        changes = []
        for path in targets:
            if files[path] == original[path]:
                continue
            payload = files[path] if path != mpath else _mcode_yaml(mtext, files[path], path)
            changes.append((path, payload, 0o600, signatures[path]))
        if changes and not readonly:
            cs._commit_staged_writes(changes)
        count = len(files[manifest]["models"])
        print(f"{count} 个模型条目，" + (f"待同步 {len(changes)} 个文件" if readonly else f"更新 {len(changes)} 个文件"))
        for path, *_ in changes:
            print(f"  {path}")
        return int(args.command == "check" and bool(changes))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aipane-models", description="管理 Claude Code、Pi 和 MiniMax Code 的本机模型清单")
    cmds = parser.add_subparsers(dest="command", required=True)
    init = cmds.add_parser("init", help="从已启用的 Pi 模型和 Claude 路线建立清单")
    init.add_argument("--provider", action="append", help="可重复，默认 aiproxy")
    init.add_argument("--gateway", action="store_true", help="核对首个提供方的本机网关目录及输出限制")
    check = cmds.add_parser("check", help="只读检查是否需要同步，存在差异返回 1")
    check.add_argument("--gateway", action="store_true")
    check.add_argument("--provider", default="aiproxy")
    sync = cmds.add_parser("sync", help="把清单合并到原生配置")
    add = cmds.add_parser("add", help="从本地网关导入一个模型并同步")
    add.add_argument("model")
    add.add_argument("--provider", default="aiproxy")
    add.add_argument("--targets", default="cpm")
    add.add_argument("--name")
    add.add_argument("--billing")
    for key in ("context", "output", "compact"):
        add.add_argument("--" + key, type=int)
    for sub in (init, sync, add):
        sub.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        return run(args, os.environ)
    except (OSError, ValueError, HTTPException, cs.CompactionSyncError) as exc:
        print(f"aipane-models: {exc}", file=sys.stderr)
    except ImportError:
        print("aipane-models: 请安装 PyYAML 6", file=sys.stderr)
    except (KeyError, TypeError, AttributeError, IndexError):
        print("aipane-models: 清单或本机配置的字段格式不正确，已停止同步", file=sys.stderr)
    return 2
