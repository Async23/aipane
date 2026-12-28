import json
import os
import selectors
import shutil
import signal
import subprocess
import time

from . import __version__
from .config import Config
from .errors import SearchError


def native_executable(provider: str, config: Config) -> str | None:
    binary = config.native_home(provider) / "bin" / provider
    if binary.is_file() and os.access(binary, os.X_OK):
        return str(binary)
    return shutil.which(provider)


def stop_client(process):
    if process.poll() is not None:
        return
    if not hasattr(os, "killpg"):
        process.kill()
        process.wait()
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    except ProcessLookupError:
        pass


class NativeAuth:
    """将令牌刷新交给拥有原始凭证的官方客户端。"""

    def refresh(self, provider: str, config: Config, timeout: float):
        executable = native_executable(provider, config)
        if not executable:
            raise SearchError("refresh_unavailable", f"刷新登录态需要安装官方 {provider} CLI")
        env = os.environ.copy()
        env["CODEX_HOME" if provider == "codex" else "GROK_HOME"] = str(
            config.native_home(provider)
        )
        if provider == "codex":
            self._codex(executable, env, config, timeout)
        else:
            self._grok(executable, env, config, timeout)

    def _codex(self, executable, env, config, timeout):
        process = subprocess.Popen(
            [executable, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=config.home,
            start_new_session=True,
        )
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + min(timeout, 40)

        def send(value):
            process.stdin.write((json.dumps(value) + "\n").encode())
            process.stdin.flush()

        try:
            send(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "aip_web_search", "version": __version__}},
                }
            )
            buffer = b""
            while time.monotonic() < deadline:
                if not selector.select(max(0, deadline - time.monotonic())):
                    break
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    break
                buffer += chunk
                if len(buffer) > 1024 * 1024:
                    break
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if message.get("id") == 1:
                        if "error" in message:
                            raise SearchError("refresh_failed", "Codex app-server 初始化失败")
                        send({"method": "initialized", "params": {}})
                        send({"id": 2, "method": "account/read", "params": {"refreshToken": True}})
                    elif message.get("id") == 2:
                        if "error" in message:
                            raise SearchError(
                                "refresh_failed", "Codex 刷新失败，请检查 codex login status"
                            )
                        return
            raise SearchError("refresh_failed", "Codex 刷新未完成，请检查 codex login status")
        except (OSError, BrokenPipeError):
            raise SearchError("refresh_failed", "无法与 Codex app-server 通信") from None
        finally:
            selector.close()
            stop_client(process)
            process.stdin.close()
            process.stdout.close()

    def _grok(self, executable, env, config, timeout):
        process = subprocess.Popen(
            [executable, "models"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=config.home,
            start_new_session=True,
        )
        try:
            if process.wait(timeout=min(timeout, 40)):
                raise SearchError("refresh_failed", "Grok 原生认证检查失败，请检查 grok 登录状态")
        except subprocess.TimeoutExpired:
            raise SearchError("refresh_failed", "Grok 原生认证检查超时") from None
        finally:
            stop_client(process)
