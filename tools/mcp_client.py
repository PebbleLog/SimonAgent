"""MCP Client 适配器：把外部 MCP Server 的工具接入 SimonAgent 的同步工具循环。

设计要点
--------
1. 官方 MCP SDK 的 Client 是异步 API，而 SimonAgent 的主循环是同步的。
   这里用一个后台线程运行持久的事件循环，保持 ClientSession 存活，
   再通过 ``asyncio.run_coroutine_threadsafe`` 把同步调用桥接进去。
2. 模块导入时不依赖 ``mcp``。没安装 mcp 或连接失败时，调用方可以降级为原生工具。
3. 一个 Server 一个进程；工具名统一加前缀（默认 ``mcp_``），避免和原生工具重名。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import sys
import threading
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .base import BaseTool

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_SERVER_ARGS = ("-m", "mcp_lab.server")
_TOOL_NAME_INVALID = re.compile(r"[^a-z0-9_]+")


class MCPUnavailableError(RuntimeError):
    """MCP 依赖缺失、Server 启动失败或连接不可用。"""


@dataclass(frozen=True, slots=True)
class MCPClientConfig:
    """一个 MCP stdio Server 的连接配置。"""

    enabled: bool = True
    command: str = ""
    args: tuple[str, ...] = _DEFAULT_SERVER_ARGS
    cwd: Path = PROJECT_ROOT
    env: dict[str, str] = field(default_factory=dict)
    timeout: float = 30.0
    tool_prefix: str = "mcp_"

    def __post_init__(self) -> None:
        if not self.command:
            object.__setattr__(self, "command", sys.executable)
        cwd = Path(self.cwd)
        if not cwd.is_absolute():
            cwd = (PROJECT_ROOT / cwd).resolve()
        object.__setattr__(self, "cwd", cwd)

    @classmethod
    def from_env(cls) -> "MCPClientConfig":
        """从 AGENT_MCP_* 环境变量读取配置；非法值直接抛 ValueError。"""
        return cls(
            enabled=_env_bool("AGENT_MCP_ENABLED", True),
            command=os.environ.get("AGENT_MCP_SERVER_COMMAND", "").strip(),
            args=_env_args("AGENT_MCP_SERVER_ARGS", _DEFAULT_SERVER_ARGS),
            cwd=Path(os.environ.get("AGENT_MCP_CWD", "").strip() or PROJECT_ROOT),
            env=_env_json_object("AGENT_MCP_ENV"),
            timeout=_env_positive_float("AGENT_MCP_TIMEOUT", 30.0),
            tool_prefix=os.environ.get("AGENT_MCP_TOOL_PREFIX", "mcp_").strip() or "mcp_",
        )


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _env_args(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if raw.startswith("["):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{name} 必须是 JSON 字符串数组") from exc
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"{name} 必须是 JSON 字符串数组")
        return tuple(value)
    return tuple(shlex.split(raw))


def _env_json_object(name: str) -> dict[str, str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{name} 必须是 JSON object") from exc
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    ):
        raise ValueError(f"{name} 必须是字符串到字符串的 JSON object")
    return dict(value)


def _env_positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是数字") from exc
    if value <= 0:
        raise ValueError(f"{name} 必须大于 0")
    return value


def sanitize_tool_name(prefix: str, remote_name: str) -> str:
    """把 MCP 工具名规范成 BaseTool 要求的小写 snake_case。"""
    raw = f"{prefix}{remote_name}".strip().lower()
    raw = _TOOL_NAME_INVALID.sub("_", raw)
    raw = re.sub(r"_+", "_", raw).strip("_")
    if not raw:
        raw = "mcp_tool"
    if not raw[0].isalpha():
        raw = f"mcp_{raw}"
    return raw[:64].rstrip("_") or "mcp_tool"


def normalize_input_schema(schema: Any) -> dict[str, Any]:
    """把 MCP 的 inputSchema 规范成 BaseTool 能接受的对象 Schema。"""
    normalized = dict(schema) if isinstance(schema, dict) else {}
    normalized["type"] = "object"
    properties = normalized.get("properties")
    if not isinstance(properties, dict):
        properties = {}
    normalized["properties"] = properties
    required = normalized.get("required")
    if not isinstance(required, list):
        required = []
    normalized["required"] = [name for name in required if name in properties]
    return normalized


def format_tool_result(tool_name: str, result: Any) -> str:
    """把 MCP CallToolResult 转成 SimonAgent 工具循环使用的字符串。"""
    parts: list[str] = []
    for block in getattr(result, "content", None) or ():
        text = getattr(block, "text", None)
        if text is not None:
            parts.append(str(text))
            continue
        if hasattr(block, "model_dump"):
            try:
                parts.append(json.dumps(block.model_dump(mode="json"), ensure_ascii=False))
                continue
            except Exception:
                pass
        parts.append(f"<{type(block).__name__}>")

    text = "\n".join(part for part in parts if part).strip()
    if getattr(result, "is_error", False):
        return f"Error: MCP 工具 '{tool_name}' 执行失败: {text or '(无错误信息)'}"
    if not text:
        structured = getattr(result, "structured_content", None)
        if structured is not None:
            text = json.dumps(structured, ensure_ascii=False)
    return text or f"(MCP 工具 '{tool_name}' 返回空结果)"


class MCPToolManager:
    """持有一个 MCP stdio 会话，并把远程工具包装成 BaseTool。"""

    def __init__(self, config: MCPClientConfig):
        self.config = config
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop_event: asyncio.Event | None = None
        self._session: Any = None
        self._remote_tools: list[Any] = []
        self._error: BaseException | None = None
        self._call_lock = threading.Lock()
        self._started = False

    @classmethod
    def from_env(cls) -> "MCPToolManager":
        return cls(MCPClientConfig.from_env())

    @property
    def remote_tools(self) -> tuple[Any, ...]:
        return tuple(self._remote_tools)

    def start(self) -> list[BaseTool]:
        """启动 Server、握手、列出工具，返回包装后的 BaseTool 列表。"""
        if not self.config.enabled:
            return []
        if self._started:
            return self.build_tools()

        try:
            import mcp  # noqa: F401
        except ImportError as exc:
            raise MCPUnavailableError(
                "缺少 mcp 依赖，请先安装 requirements.txt"
            ) from exc

        self._loop = asyncio.new_event_loop()
        self._ready.clear()
        self._error = None
        self._thread = threading.Thread(
            target=self._run, name="simonagent-mcp", daemon=True
        )
        self._thread.start()

        if not self._ready.wait(self.config.timeout):
            self.stop()
            raise MCPUnavailableError("MCP Server 启动超时")
        if self._error is not None:
            self.stop()
            raise MCPUnavailableError(f"MCP Server 启动失败: {self._error}")

        self._started = True
        return self.build_tools()

    def _run(self) -> None:
        assert self._loop is not None
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._serve())
        except BaseException as exc:  # noqa: BLE001 - 需要把后台异常带回 start()
            self._error = exc
        finally:
            self._ready.set()
            try:
                self._loop.close()
            except Exception:
                pass

    async def _serve(self) -> None:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(
            command=self.config.command,
            args=list(self.config.args),
            cwd=str(self.config.cwd),
            env={**self.config.env, "PYTHONUTF8": "1"},
        )
        self._stop_event = asyncio.Event()
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                self._session = session
                await session.initialize()
                result = await session.list_tools()
                self._remote_tools = list(result.tools)
                self._ready.set()
                await self._stop_event.wait()
        self._session = None

    def build_tools(self) -> list[BaseTool]:
        """把已发现的 MCP 工具包装成 BaseTool；名称冲突时自动加后缀。"""
        tools: list[BaseTool] = []
        used_names: set[str] = set()

        for remote in self._remote_tools:
            remote_name = str(getattr(remote, "name", "")).strip()
            if not remote_name:
                continue

            base_name = sanitize_tool_name(self.config.tool_prefix, remote_name)
            name = base_name
            suffix = 2
            while name in used_names:
                name = f"{base_name[:60]}_{suffix}"
                suffix += 1
            used_names.add(name)

            description = (getattr(remote, "description", "") or "").strip()
            if len(description) < 10:
                description = f"MCP 工具 '{remote_name}'（来自外部 MCP Server）"

            tools.append(
                BaseTool(
                    name=name,
                    description=description,
                    input_schema=normalize_input_schema(
                        getattr(remote, "input_schema", {})
                    ),
                    handler=self._make_handler(remote_name),
                )
            )
        return tools

    def _make_handler(self, remote_name: str):
        def handler(arguments: dict[str, Any]) -> str:
            return self.call_tool(remote_name, arguments)

        return handler

    def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        """同步调用远程工具；失败时返回可回填给模型的错误字符串。"""
        session = self._session
        loop = self._loop
        if (
            session is None
            or loop is None
            or not loop.is_running()
            or loop.is_closed()
        ):
            return f"Error: MCP 未连接，无法调用工具 '{name}'"

        future = None
        try:
            with self._call_lock:
                future = asyncio.run_coroutine_threadsafe(
                    session.call_tool(name, arguments), loop
                )
                result = future.result(timeout=self.config.timeout)
        except FutureTimeoutError:
            if future is not None:
                future.cancel()
            return f"Error: MCP 工具 '{name}' 调用超时（{self.config.timeout:g} 秒）"
        except Exception as exc:
            return f"Error: MCP 工具 '{name}' 调用失败: {exc}"

        return format_tool_result(name, result)

    def stop(self) -> None:
        """关闭会话和后台事件循环；可重复调用。"""
        loop = self._loop
        stop_event = self._stop_event
        thread = self._thread

        if loop is not None and stop_event is not None:
            try:
                if loop.is_running() and not loop.is_closed():
                    loop.call_soon_threadsafe(stop_event.set)
            except RuntimeError:
                pass

        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
            if thread.is_alive():
                logger.warning("MCP 后台线程未能在 5 秒内退出")

        self._loop = None
        self._thread = None
        self._stop_event = None
        self._session = None
        self._started = False


__all__ = (
    "MCPClientConfig",
    "MCPToolManager",
    "MCPUnavailableError",
    "format_tool_result",
    "normalize_input_schema",
    "sanitize_tool_name",
)
