#!/usr/bin/env python3
"""Start Claude Code with a context window matched to the chosen model."""

from __future__ import annotations

import copy
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from model_picker import (
    EFFORT_ENV, NATIVE_EFFORT_LEVELS, SETTINGS_EFFORT_LEVELS, ModelSelection, canonical_effort,
    cli_requests_ultracode, configured_effort_env, model_effort_levels, model_settings, select_model_and_effort,
)
from cliproxy_efforts import picker_routes


HOME = Path.home()
CONFIG = Path(os.environ.get("CLAUDE_CONFIG_DIR", "").strip() or (HOME / ".claude")).expanduser()
NATIVE_CLAUDE = HOME / ".local/bin/claude"
MODEL_METADATA = CONFIG / "model-routing.json"
MANAGEMENT_COMMANDS = {
    "agents", "attach", "auth", "doctor", "install", "logs", "mcp", "plugin",
    "remote-control", "rm", "setup-token", "stop", "update", "upgrade",
}
ALIASES = {
    "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "fable": "ANTHROPIC_DEFAULT_FABLE_MODEL",
}


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise ValueError(f"无法读取 {path}: {error}") from error
    if not isinstance(data, dict):
        raise ValueError(f"{path} 必须是 JSON 对象")
    return data


def read_picker_state() -> dict:
    try:
        return read_json(CONFIG / "model-picker-state.json")
    except ValueError:
        return {}


def remembered_model(options: list[dict], models: dict, state: dict | None = None) -> str | None:
    """Only offer a remembered choice that is still in the current menu."""
    data = read_picker_state() if state is None else state
    model = data.get("last_model")
    if (isinstance(model, str) and model in models
            and any(option.get("model") == model for option in options)):
        return model
    return None


def remembered_efforts(state: dict, models: dict) -> tuple[dict[str, str], dict[str, str]]:
    """Extract valid per-model remembered efforts and their recorded base defaults."""
    raw_efforts = state.get("effort_by_model")
    raw_bases = state.get("base_effort_by_model")
    efforts = (
        {k: v for k, v in raw_efforts.items() if isinstance(k, str) and isinstance(v, str) and k in models}
        if isinstance(raw_efforts, dict)
        else {}
    )
    bases = (
        {k: v for k, v in raw_bases.items() if isinstance(k, str) and isinstance(v, str) and k in models}
        if isinstance(raw_bases, dict)
        else {}
    )
    return efforts, bases


def remember_model(
    model: str,
    *,
    selection: ModelSelection | None = None,
    is_resume: bool = False,
    previous_state: dict | None = None,
) -> None:
    """Atomically replace the last confirmed choice, independently of settings."""
    state = read_picker_state() if previous_state is None else previous_state
    raw_efforts = state.get("effort_by_model")
    raw_bases = state.get("base_effort_by_model")
    efforts = (
        {k: v for k, v in raw_efforts.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(raw_efforts, dict)
        else {}
    )
    bases = (
        {k: v for k, v in raw_bases.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(raw_bases, dict)
        else {}
    )
    if selection is not None and not is_resume:
        if selection.explicit_effort:
            chosen = selection.effort or "default"
            if chosen == selection.base_effort:
                efforts.pop(model, None)
                bases.pop(model, None)
            else:
                efforts[model] = chosen
                bases[model] = selection.base_effort
        elif model in efforts and bases.get(model) != selection.base_effort:
            efforts.pop(model, None)
            bases.pop(model, None)
    payload: dict[str, object] = {"last_model": model}
    if efforts:
        payload["effort_by_model"] = efforts
        payload["base_effort_by_model"] = {k: bases.get(k, "default") for k in efforts}
    temporary = None
    try:
        fd, filename = tempfile.mkstemp(prefix=".model-picker-", suffix=".json", dir=CONFIG)
        temporary = Path(filename)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
            stream.write("\n")
        temporary.replace(CONFIG / "model-picker-state.json")
    except OSError as error:
        print(f"claude-window: 无法记住本次选择（{error}）；仍使用 {model} 启动", file=sys.stderr)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def remember_workspace_trust() -> None:
    """Opted-in launches trust their cwd and Git checkout before Claude starts."""
    paths = {str(Path.cwd().resolve())}
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"],
            capture_output=True, text=True, timeout=3,
        )
        if result.returncode == 0:
            root, common = result.stdout.rstrip("\n").split("\n", 1)
            paths.add(str(Path(root).resolve()))
            # Linked worktrees share trust with the main checkout.
            if Path(common).name == ".git":
                paths.add(str(Path(common).resolve().parent))
    except FileNotFoundError:
        pass

    legacy = CONFIG / ".config.json"
    config = legacy if legacy.exists() else (
        CONFIG if os.environ.get("CLAUDE_CONFIG_DIR") else HOME
    ) / ".claude.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    # Use Claude's proper-lockfile directory so concurrent native config saves
    # and other launchers all read the latest contents under the same lock.
    lock = Path(str(config) + ".lock")
    deadline = time.monotonic() + 3
    while True:
        try:
            lock.mkdir(mode=0o700)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"等待 {lock} 超时")
            time.sleep(0.05)
    temporary = None
    try:
        data = read_json(config) if config.exists() else {}
        projects = data.setdefault("projects", {})
        if not isinstance(projects, dict):
            raise ValueError(f"{config} 的 projects 必须是对象")
        changed = False
        for path in paths:
            project = projects.setdefault(path, {})
            if not isinstance(project, dict):
                raise ValueError(f"{config} 的项目 {path} 必须是对象")
            if project.get("hasTrustDialogAccepted") is not True:
                project["hasTrustDialogAccepted"] = True
                changed = True
        if not changed:
            return
        target = config.resolve()
        fd, filename = tempfile.mkstemp(prefix=".claude-trust-", suffix=".json", dir=target.parent)
        temporary = Path(filename)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        lock.rmdir()


def canonical_model(value: str, settings: dict) -> str:
    model = value.strip().lower()
    if model.endswith("[1m]"):
        model = model[:-4]
    model = settings.get("env", {}).get(ALIASES.get(model, ""), model)
    if model.startswith("claude-fable-5-dd-"):
        model = model.removeprefix("claude-fable-5-dd-")[::-1]
    return {
        "grok-4.6-build": "grok-4.6",
        "grok-4.7-build": "grok-4.7",
        "deepseek-v4-flash": "deepseek-flash",
    }.get(model, model)


def take_option(args: list[str], option: str) -> tuple[list[str], str | None]:
    result = []
    value = None
    iterator = iter(args)
    for arg in iterator:
        if arg == "--":
            result.append(arg)
            result.extend(iterator)
            break
        if arg == option:
            try:
                value = next(iterator)
            except StopIteration as error:
                raise ValueError(f"{option} 后面缺少值") from error
        elif arg.startswith(option + "="):
            value = arg.split("=", 1)[1]
        else:
            result.append(arg)
    return result, value


def load_extra_settings(value: str | None) -> dict:
    if value is None:
        return {}
    stripped = value.lstrip()
    if stripped.startswith("{"):
        try:
            data = json.loads(value)
        except ValueError as error:
            raise ValueError(f"--settings 不是有效的 JSON: {error}") from error
        if not isinstance(data, dict):
            raise ValueError("--settings 必须是 JSON 对象")
        return data
    return read_json(Path(value).expanduser())


def resume_model(args: list[str], settings: dict) -> str | None:
    """Recover the last requested model without exposing transcript contents."""
    projects = CONFIG / "projects"
    path = None
    for index, arg in enumerate(args):
        if arg in ("--continue", "-c"):
            project = re.sub(r"[^A-Za-z0-9-]", "-", str(Path.cwd().resolve()))
            candidates = list((projects / project).glob("*.jsonl"))
            if candidates:
                path = max(candidates, key=lambda item: item.stat().st_mtime_ns)
            break
        if arg in ("--resume", "-r"):
            identifier = args[index + 1] if index + 1 < len(args) else ""
        elif arg.startswith("--resume="):
            identifier = arg.split("=", 1)[1]
        else:
            continue
        if re.fullmatch(r"[0-9a-fA-F-]{8,36}", identifier):
            candidates = list(projects.glob("*/" + identifier + "*.jsonl"))
            if len(candidates) == 1:
                path = candidates[0]
        break
    if path is None:
        return None
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(max(0, size - 32 * 1024 * 1024))
            lines = stream.read().splitlines()
        for line in reversed(lines):
            try:
                item = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(item, dict):
                continue
            if item.get("type") != "assistant":
                continue
            message = item.get("message") or {}
            candidate = item.get("requestedModel") or (message.get("model") if isinstance(message, dict) else None)
            if isinstance(candidate, str) and candidate not in ("<synthetic>", "unknown"):
                return canonical_model(candidate, settings)
    except OSError:
        return None
    return None


def vertex_environment(config: dict) -> dict[str, str]:
    source = Path(config["credentials"]).expanduser()
    credential = read_json(source)
    if credential.get("disabled"):
        raise ValueError(f"Vertex 凭证已停用: {source}")
    account = credential.get("service_account", credential)
    if not isinstance(account, dict) or account.get("type") != "service_account" or not account.get("project_id"):
        raise ValueError(f"Vertex 需要 Google 服务账号凭证: {source}")
    adc = source
    if account is not credential:
        # Google ADC expects the service account at the top level. Keep a
        # private, atomically refreshed copy so detached sessions can renew tokens.
        directory = CONFIG / "cache" / "vertex-adc"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        adc = directory / "service-account.json"
        content = json.dumps(account, ensure_ascii=False) + "\n"
        if not adc.exists() or adc.stat().st_mode & 0o077 or adc.read_text() != content:
            fd, name = tempfile.mkstemp(dir=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(content)
                os.replace(name, adc)
            finally:
                Path(name).unlink(missing_ok=True)
    env = {
        "CLAUDE_CODE_USE_VERTEX": "1",
        "CLOUD_ML_REGION": config.get("region", "global"),
        "ANTHROPIC_VERTEX_PROJECT_ID": config.get("project_id", account["project_id"]),
        "GOOGLE_APPLICATION_CREDENTIALS": str(adc),
        "ANTHROPIC_BASE_URL": "",
        "ANTHROPIC_AUTH_TOKEN": "",
        "ANTHROPIC_API_KEY": "",
        "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "0",
    }
    proxy = config.get("https_proxy", credential.get("proxy_url"))
    if proxy:
        env["HTTPS_PROXY"] = proxy
    return env


def custom_provider_config(metadata: dict, provider: str) -> tuple[dict[str, str], dict]:
    providers = metadata.get("providers")
    config = providers.get(provider) if isinstance(providers, dict) else None
    if not isinstance(config, dict):
        raise ValueError(f"请先在 {MODEL_METADATA} 中配置 providers.{provider}")
    raw_env = config.get("env", {})
    if not isinstance(raw_env, dict):
        raise ValueError(f"providers.{provider}.env 必须是对象")
    env: dict[str, str] = {}
    for key, value in raw_env.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError(f"providers.{provider}.env 的键值必须是字符串")
        env[key] = value
    raw_defaults = config.get("model_defaults", {})
    if not isinstance(raw_defaults, dict):
        raise ValueError(f"providers.{provider}.model_defaults 必须是对象")
    return env, raw_defaults


def make_overlay(settings: dict, metadata: dict, extra: dict, model: str) -> dict:
    models = metadata["models"]
    provider = models[model].get("provider")
    same_provider = {name for name, row in models.items() if row.get("provider") == provider}
    window = models[model]["context_tokens"]
    compatible = {name for name in same_provider if models[name].get("context_tokens") == window}
    overlay = copy.deepcopy(extra)
    env = overlay.setdefault("env", {})
    if not isinstance(env, dict):
        raise ValueError("--settings 中的 env 必须是对象")
    defaults = settings.get("env", {})
    if provider == "vertex":
        config = metadata.get("vertex", {})
        if not config.get("credentials"):
            raise ValueError(f"请先在 {MODEL_METADATA} 中配置 vertex.credentials")
        env.update(vertex_environment(config))
        defaults = config.get("model_defaults", {})
    elif provider is not None:
        provider_env, defaults = custom_provider_config(metadata, provider)
        env.update(provider_env)
        if "vertex" in metadata:
            env.setdefault("CLAUDE_CODE_USE_VERTEX", "0")
    elif "vertex" in metadata:
        env["CLAUDE_CODE_USE_VERTEX"] = "0"
    env["ANTHROPIC_MODEL"] = model
    env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(window)
    configured_subagent = canonical_model(
        str(env.get("CLAUDE_CODE_SUBAGENT_MODEL", defaults.get("CLAUDE_CODE_SUBAGENT_MODEL", "gpt-6.1-sol"))),
        settings,
    )
    subagent = configured_subagent if configured_subagent in same_provider else model
    env["CLAUDE_CODE_SUBAGENT_MODEL"] = subagent
    env["CLAUDE_CODE_SUBAGENT_MODEL_FORCE"] = "1"
    for alias, family in ALIASES.items():
        requested = canonical_model(str(env.get(family, defaults.get(family, model))), settings)
        allowed = same_provider if alias == "haiku" else compatible
        if requested not in allowed:
            env[family] = model
        elif alias == "haiku" or provider is not None:
            env[family] = requested
    overlay["model"] = model
    picker = settings.get("modelPicker", {})
    options = [copy.deepcopy(item) for item in picker.get("options", []) if item.get("model") in compatible]
    overlay["modelPicker"] = {"options": options, "replaceBuiltInOptions": True}
    return overlay


def default_effort_args(model: str, route: dict, args: list[str], extra: dict) -> list[str]:
    """Supply the model's launch default only when the caller did not choose a level."""
    level = route.get("default_effort")
    cli_args = args[:args.index("--")] if "--" in args else args
    if level is None or any(arg.partition("=")[0] == "--effort" for arg in cli_args):
        return []
    per_model = extra.get("modelSettings")
    selected = per_model.get(model) if isinstance(per_model, dict) else None
    if "effortLevel" in extra or (isinstance(selected, dict) and "effortLevel" in selected):
        return []
    level = canonical_effort(level)
    if level in NATIVE_EFFORT_LEVELS and level in model_effort_levels(route):
        return ["--effort", level]
    return []


def picked_launch_argv(
    args: list[str],
    args_without_effort: list[str],
    selection: ModelSelection,
    settings: dict,
    overlay: dict,
    cli_effort: str | None,
) -> list[str]:
    """Project the chosen effort onto the native settings and command line."""
    model, chosen, source = selection.model, selection.effort, selection.effort_source
    overlay_model = model_settings(overlay, model)
    for scope in (overlay_model, overlay):
        if not isinstance(scope, dict) or "effortLevel" not in scope:
            continue
        level = canonical_effort(scope.get("effortLevel"))
        if chosen and level in selection.levels and level in SETTINGS_EFFORT_LEVELS:
            scope["effortLevel"] = level
        else:
            del scope["effortLevel"]
    # --settings outranks settings.json. Within each file the model key wins.
    native_setting = None
    for scope in (overlay_model, overlay, model_settings(settings, model), settings):
        value = scope.get("effortLevel")
        if value in SETTINGS_EFFORT_LEVELS:
            native_setting = value
            break

    # Native Claude also reads the user's settings.json. Omitting an overlay
    # field cannot clear it. Its documented "auto" environment value can.
    resume_keeps_setting = source == "resume" and native_setting in selection.levels
    env_value = None
    if source == "env":
        env_value = chosen or "auto"
    elif source == "fixed" or (chosen is None and native_setting is not None and not resume_keeps_setting):
        env_value = "auto"
    elif configured_effort_env(settings, overlay) is not None:
        env_value = ""
    if env_value is not None:
        overlay["env"][EFFORT_ENV] = os.environ[EFFORT_ENV] = env_value

    argv = [*args_without_effort, "--model", model]
    if cli_requests_ultracode(cli_effort) and "xhigh" in selection.levels and not selection.explicit_effort:
        argument = "ultracode"
    elif chosen is None or source == "env" or (source in ("extra", "settings") and chosen == native_setting):
        return argv
    else:
        argument = chosen
    cli_args = args[:args.index("--")] if "--" in args else args
    if not selection.explicit_effort and f"--effort={argument}" in cli_args:
        return [f"--effort={argument}", *argv]
    return ["--effort", argument, *argv]


def run_with_private_settings(argv: list[str], overlay: dict) -> int:
    # An incoming settings file can contain credentials. Keep it out of argv.
    fd, filename = tempfile.mkstemp(prefix="claude-window-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(overlay, stream, ensure_ascii=False)
        command = [str(NATIVE_CLAUDE), *argv, "--settings", filename]
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            def reset_signals():
                signal.signal(signal.SIGINT, signal.SIG_DFL)
            return subprocess.call(command, preexec_fn=reset_signals)
        finally:
            signal.signal(signal.SIGINT, previous)
    finally:
        Path(filename).unlink(missing_ok=True)


def main() -> int:
    args = sys.argv[1:]
    # This marker belongs only to the recovery launcher, not to Claude or its
    # child processes. Ordinary interactive resumes still show the picker.
    automatic_recovery = os.environ.pop("AIPANE_AUTO_RESUME", "") == "1"
    if any(arg in ("--help", "-h", "--version", "-v") for arg in args) or (args and args[0] in MANAGEMENT_COMMANDS):
        os.execv(NATIVE_CLAUDE, ["claude", *args])
    if CONFIG != HOME / ".claude" and not MODEL_METADATA.exists():
        # Other Claude profiles own their own model configuration.
        os.execv(NATIVE_CLAUDE, ["claude", *args])
    settings = read_json(CONFIG / "settings.json")
    metadata = read_json(MODEL_METADATA)
    args, requested = take_option(args, "--model")
    args, extra_arg = take_option(args, "--settings")
    args_without_effort, cli_effort = take_option(args, "--effort")
    _, cli_autocompact = take_option(args, "--autocompact")
    extra = load_extra_settings(extra_arg)
    explicit_default = (extra.get("env", {}).get("ANTHROPIC_MODEL")
                        if isinstance(extra.get("env", {}), dict) else None)
    explicit_default = explicit_default or os.environ.get("ANTHROPIC_MODEL") or extra.get("model")
    resumed = resume_model(args, settings)
    interactive = (sys.stdin.isatty() and sys.stdout.isatty()
                   and not any(arg in ("-p", "--print", "--bg", "--background") for arg in args))
    is_resume = any(arg in ("-c", "--continue", "-r", "--resume") or arg.startswith("--resume=") for arg in args)
    automatic_resume = automatic_recovery and is_resume
    if is_resume and not interactive and not (requested or explicit_default or resumed):
        raise ValueError("无法确定恢复会话使用的模型，请通过 --model 指定")
    options = settings.get("modelPicker", {}).get("options", [])
    picked = requested is None and interactive and not automatic_resume
    picker_state = read_picker_state() if picked else {}
    remembered = remembered_model(options, metadata["models"], picker_state) if picked else None
    if explicit_default:
        default_badge = "指定"
    elif resumed:
        default_badge = "恢复"
    elif remembered:
        default_badge = "上次"
    else:
        default_badge = "默认"
    default_model = explicit_default or resumed or remembered or settings.get("model", "")
    default = canonical_model(str(default_model), settings)
    model = canonical_model(requested, settings) if requested else default
    selection: ModelSelection | None = None
    if automatic_resume and requested is None:
        if not resumed:
            raise ValueError("无法确定自动恢复会话的原模型，请通过 --model 指定")
        model = resumed
    elif picked:
        rem_efforts, rem_bases = remembered_efforts(picker_state, metadata["models"])
        selection = select_model_and_effort(
            options,
            picker_routes(metadata, settings, extra),
            default,
            settings=settings,
            extra=extra,
            cli_effort=cli_effort,
            cli_autocompact=cli_autocompact,
            remembered_efforts=rem_efforts,
            remembered_base_efforts=rem_bases,
            is_resume=is_resume,
            default_badge=default_badge,
        )
        model = selection.model
        # Atomically reload settings + metadata together in case compaction windows were edited via Ctrl+O.
        try:
            reloaded_settings = read_json(CONFIG / "settings.json")
            reloaded_metadata = read_json(MODEL_METADATA)
        except ValueError as err:
            print(f"claude-window: 重新读取配置失败（{err}）；沿用启动前配置", file=sys.stderr)
        else:
            if isinstance(reloaded_metadata.get("models"), dict) and model in reloaded_metadata["models"]:
                settings = reloaded_settings
                metadata = reloaded_metadata
    if model not in metadata.get("models", {}):
        raise ValueError(f"模型 {model!r} 没有配置窗口，请先在 {MODEL_METADATA} 中配置")
    route = metadata["models"][model]
    overlay = make_overlay(settings, metadata, extra, model)
    if selection is not None:
        argv = picked_launch_argv(args, args_without_effort, selection, settings, overlay, cli_effort)
    else:
        argv = [*args, "--model", model]
        if not is_resume:
            argv.extend(default_effort_args(model, route, args, extra))
    provider = route.get("provider")
    vertex = provider == "vertex"
    custom_provider = provider is not None and not vertex
    if vertex or custom_provider:
        # The SDK and status line can inspect the environment before settings load.
        os.environ.update({k: v for k, v in overlay["env"].items() if isinstance(v, str)})
    elif "vertex" in metadata:
        os.environ["CLAUDE_CODE_USE_VERTEX"] = "0"
    if picked:
        remember_model(
            model,
            selection=selection,
            is_resume=is_resume,
            previous_state=picker_state,
        )
    if metadata.get("auto_trust_workspace") is True and interactive:
        try:
            remember_workspace_trust()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"claude-window: 无法记录目录信任（{error}）；继续由 Claude 确认", file=sys.stderr)
    if extra_arg is not None or vertex or custom_provider:
        return run_with_private_settings(argv, overlay)
    os.execv(NATIVE_CLAUDE, ["claude", *argv, "--settings", json.dumps(overlay, ensure_ascii=False)])
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as error:
        print(f"claude-window: {error}", file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("已取消启动。", file=sys.stderr)
        raise SystemExit(130)
