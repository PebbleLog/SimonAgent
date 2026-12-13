# MCP 接入 SimonAgent：简明学习教程

> 目标：用最短路径理解「Agent 怎么调用 MCP」，并附上本次改动的全部代码。
> 本文放在项目根目录，代码与仓库当前文件一致。

---

## 1. 一句话原理

**MCP Server 是被动的**，它只等 Client 发请求；真正触发调用的是 Agent 里的模型。

Agent 启动时连接 Server、发现工具、把它们注册成普通工具；模型返回 `tool_use` 后，适配器把这次调用转发给 MCP Server。

---

## 2. 完整链路

```text
用户输入
  → 模型返回 tool_use（例如 mcp_read_project_file）
  → core/loop.py
  → tools/registry.execute_tool
  → tools/mcp_client.py 的同步 handler
  → 后台 asyncio 事件循环
  → ClientSession.call_tool
  → stdio JSON-RPC
  → mcp_lab/server.py
  → 结果回填 tool_result
  → 模型继续回答
```

---

## 3. 只需要理解 4 个点

1. **stdio**：MCP Server 是本地子进程，stdin/stdout 传 JSON-RPC；stdout 不能 `print` 调试信息。
2. **异步桥接**：官方 Client 是 async，SimonAgent 是 sync。用一个后台线程跑事件循环，`run_coroutine_threadsafe` 把同步调用送进去。
3. **动态注册**：`list_tools()` 拿到的远程工具要包装成 `BaseTool`，加 `mcp_` 前缀，注册进 `TOOLS`，模型才看得到。
4. **失败降级**：MCP 连不上时只打印提示，Agent 继续用 7 个原生工具，不阻塞对话。

---

## 4. 全部代码

### 4.1 MCP Server：`mcp_lab/server.py`

```python
"""SimonAgent MCP 服务器（stdio 传输）。

运行方式（在项目根目录）：
    .venv/Scripts/python.exe -m mcp_lab.server

重要：stdio 传输把 stdout 专门用于 JSON-RPC 报文，任何 print 到 stdout
都会破坏协议。因此这里只调用纯函数，不经过会打印日志的 tools.registry。
"""

from __future__ import annotations

import sys
from pathlib import Path

# 允许直接 `python mcp_lab/server.py` 启动；MCP Host 通常把 server 当脚本拉起。
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from tools.builtin.calculator import calculate
from tools.builtin.workspace import read_workspace_file

mcp = MCPServer(
    "SimonAgent Lab",
    version="0.1.0",
    instructions=(
        "SimonAgent 的 MCP Server：提供 calculator 和 read_project_file 两个工具、"
        "一个 README 资源和一个项目讲解提示词。"
    ),
)


@mcp.tool()
def calculator(expression: str) -> str:
    """安全计算数学表达式，支持基础运算、常量和常用数学函数。"""
    result = calculate(expression)
    if result.startswith("Error:"):
        # ToolError 会被 SDK 转成 isError=true 的工具结果，
        # 与 JSON-RPC 协议层错误不是一回事。
        raise ToolError(result)
    return result


@mcp.tool()
def read_project_file(path: str, start_line: int = 1, max_lines: int = 120) -> str:
    """按行读取 SimonAgent 项目内的安全文本文件（相对路径）。"""
    result = read_workspace_file(path, start_line, max_lines)
    if result.startswith("Error:"):
        raise ToolError(result)
    return result


@mcp.resource("simonagent://readme", name="project-readme", mime_type="text/markdown")
def project_readme() -> str:
    """SimonAgent 项目 README 的前 4000 个字符（只读资源示例）。"""
    return (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")[:4000]


@mcp.prompt()
def explain_project(focus: str = "整体架构") -> str:
    """生成一个讲解 SimonAgent 项目的提示词模板。"""
    return (
        "你是一名代码讲解助手。请先使用 read_project_file 阅读相关文件，"
        f"然后用中文讲解 SimonAgent 项目的{focus}，并给出关键文件路径。"
    )


if __name__ == "__main__":
    # 不传参数时默认使用 stdio 传输：stdin/stdout 上收发 JSON-RPC。
    mcp.run()
```

要点：`@mcp.tool()` 会根据函数签名和 docstring 自动生成工具 Schema；`mcp.run()` 默认走 stdio。

### 4.2 `mcp_lab/__init__.py`

```python
"""MCP Server 包：把 SimonAgent 的工具通过 stdio 暴露给 MCP Client。"""
```

### 4.3 MCP Client 适配器：`tools/mcp_client.py`

```python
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
```

**建议阅读顺序**：`start()` → `_serve()` → `build_tools()` → `call_tool()` → `stop()`。
配置解析、名称清洗、结果格式化可以先浏览，不影响理解主流程。

### 4.4 动态注册：`tools/registry.py`（只列改动）

```python
from collections.abc import Iterable

# ... 原有静态工具表 REGISTERED_TOOLS 和 execute_tool 保持不变 ...

_TOOLS_BY_NAME = MappingProxyType({tool.name: tool for tool in REGISTERED_TOOLS})
TOOLS = [tool.to_schema() for tool in REGISTERED_TOOLS]

_DYNAMIC_TOOLS: dict[str, BaseTool] = {}


def _all_tools() -> tuple[BaseTool, ...]:
    return (*REGISTERED_TOOLS, *_DYNAMIC_TOOLS.values())


def _refresh_tools() -> None:
    """把静态工具和运行时工具合并，并原位更新对外的 TOOLS。"""
    global _TOOLS_BY_NAME
    tools = _all_tools()
    _TOOLS_BY_NAME = MappingProxyType({tool.name: tool for tool in tools})
    TOOLS[:] = [tool.to_schema() for tool in tools]


def register_tools(tools: Iterable[BaseTool]) -> None:
    """注册运行时工具（例如 MCP 工具）；同名工具会被拒绝。"""
    pending: dict[str, BaseTool] = {}
    existing = {tool.name for tool in _all_tools()}
    for tool in tools:
        if not isinstance(tool, BaseTool):
            raise TypeError("register_tools 只接受 BaseTool")
        if tool.name in existing or tool.name in pending:
            raise ValueError(f"工具名称重复: {tool.name}")
        pending[tool.name] = tool
    _DYNAMIC_TOOLS.update(pending)
    _refresh_tools()


def clear_dynamic_tools() -> None:
    """清空运行时注册的工具（测试或热重载使用）。"""
    _DYNAMIC_TOOLS.clear()
    _refresh_tools()
```

关键：`TOOLS[:] = ...` 是**原位更新**。`core/loop.py` 在导入时已经持有 `TOOLS` 这个列表对象，原位修改才能让它看到新注册的 MCP 工具。

### 4.5 工具包导出：`tools/__init__.py`

```python
"""SimonAgent 工具系统的公共入口。"""

from .chain import REGISTERED_CHAINS, ChainStep, ToolChain, execute_chain
from .parallel_executor import async_execute_tools, execute_tools_parallel
from .registry import (
    REGISTERED_TOOLS,
    TOOLS,
    clear_dynamic_tools,
    execute_tool,
    register_tools,
)
from .trace import TRACER, ToolTracer

__all__ = (
    "REGISTERED_TOOLS",
    "TOOLS",
    "execute_tool",
    "register_tools",
    "clear_dynamic_tools",
    "TRACER",
    "ToolTracer",
    "execute_tools_parallel",
    "async_execute_tools",
    "ChainStep",
    "ToolChain",
    "REGISTERED_CHAINS",
    "execute_chain",
)
```

### 4.6 启动入口：`agent.py`

```python
"""SimonAgent 的命令行入口。

请在项目父目录运行：
    python -m SimonAgent.agent

启动时会尝试连接 MCP Server，把远程工具注册进现有工具注册表；连接失败则自动
降级为只使用原生工具，不阻塞正常对话。
"""

from .core import AgentRunner
from .tools.mcp_client import MCPUnavailableError, MCPToolManager
from .tools.registry import register_tools


def main() -> None:
    """创建并启动一个交互式 Agent 会话。"""
    manager: MCPToolManager | None = None
    try:
        manager = MCPToolManager.from_env()
        tools = manager.start()
        register_tools(tools)
        if tools:
            print(f"[MCP 已连接]: 注册 {len(tools)} 个工具")
    except MCPUnavailableError as exc:
        print(f"[MCP 未启用，继续使用原生工具]: {exc}")
    except Exception as exc:
        print(f"[MCP 初始化失败，继续使用原生工具]: {exc}")
        if manager is not None:
            manager.stop()

    try:
        AgentRunner().run()
    finally:
        if manager is not None:
            manager.stop()


if __name__ == "__main__":
    main()
```

流程：连接 → 注册 → 运行 Agent → 退出时关闭 MCP。

### 4.7 依赖与配置

`requirements.txt`：

```text
anthropic>=0.40,<1
python-dotenv>=1.0,<2
PyYAML>=6.0,<7
mcp>=2,<3
```

`.env.example`：

```dotenv
# 模型服务（Anthropic Messages API 或兼容端点）
ANTHROPIC_API_KEY=your_api_key_here
ANTHROPIC_BASE_URL=https://api.anthropic.com
ANTHROPIC_MODEL=your_model_name

# 网络搜索；不使用 web_search 时可以暂不配置
TAVILY_API_KEY=your_tavily_api_key_here

# 上下文窗口
AGENT_MAX_TURNS=20
AGENT_CONTEXT_MAX_MESSAGES=40
AGENT_CONTEXT_MAX_TOKENS=12000
AGENT_TOOL_RESULT_MAX_CHARS=3000

# LLM 记忆压缩
AGENT_MEMORY_COMPACT_AFTER=18
AGENT_MEMORY_COMPACT_AFTER_TOKENS=8000
AGENT_RECENT_MESSAGES=10

# 单轮执行护栏
AGENT_MAX_STEPS=8
AGENT_MAX_OUTPUT_TOKENS=1000

# templates/ 下的人设文件名
AGENT_SOUL_FILE=SOUL.md

# MCP Client（启动时连接本地 MCP Server；连接失败自动降级为原生工具）
AGENT_MCP_ENABLED=true
# 留空表示使用当前 Python 解释器
AGENT_MCP_SERVER_COMMAND=
AGENT_MCP_SERVER_ARGS=-m mcp_lab.server
AGENT_MCP_TIMEOUT=30
AGENT_MCP_TOOL_PREFIX=mcp_
# 可选：Server 工作目录（默认项目包目录）
# AGENT_MCP_CWD=
# 可选：传给 Server 的环境变量（JSON object）
# AGENT_MCP_ENV={"API_KEY":"value"}
```

`.gitignore` 改动：

```diff
 # Python 运行产物
 __pycache__/
+.venv/
```

### 4.8 测试：`tests/test_mcp_client.py`

```python
"""MCP Client 适配器的纯逻辑、动态注册和端到端连接测试。"""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ..tools import TOOLS, clear_dynamic_tools, execute_tool, register_tools
from ..tools.base import BaseTool
from ..tools.mcp_client import (
    MCPClientConfig,
    format_tool_result,
    normalize_input_schema,
    sanitize_tool_name,
)

try:  # mcp 是可选的：未安装时跳过集成测试，但纯逻辑测试仍然运行。
    import mcp as _mcp  # noqa: F401

    HAS_MCP = True
except ImportError:
    HAS_MCP = False


class TestMCPHelpers(unittest.TestCase):
    def test_sanitize_tool_name(self):
        self.assertEqual(sanitize_tool_name("mcp_", "read-file"), "mcp_read_file")
        self.assertEqual(sanitize_tool_name("", "123tool"), "mcp_123tool")
        self.assertLessEqual(len(sanitize_tool_name("mcp_", "x" * 100)), 64)

    def test_normalize_input_schema(self):
        schema = normalize_input_schema({"properties": {"x": {"type": "string"}}})
        self.assertEqual(schema["type"], "object")
        self.assertEqual(schema["required"], [])

        schema = normalize_input_schema(
            {"type": "object", "properties": {}, "required": ["missing"]}
        )
        self.assertEqual(schema["required"], [])
        self.assertEqual(schema["properties"], {})

        schema = normalize_input_schema(None)
        self.assertEqual(schema["type"], "object")
        self.assertEqual(schema["properties"], {})

    def test_format_tool_result(self):
        block = SimpleNamespace(text="hello")
        result = SimpleNamespace(content=[block], is_error=False, structured_content=None)
        self.assertEqual(format_tool_result("demo", result), "hello")

        result = SimpleNamespace(content=[block], is_error=True, structured_content=None)
        self.assertIn("Error: MCP 工具 'demo' 执行失败", format_tool_result("demo", result))

        result = SimpleNamespace(
            content=[], is_error=False, structured_content={"answer": 42}
        )
        self.assertIn('"answer": 42', format_tool_result("demo", result))

    def test_config_from_env(self):
        with patch.dict(os.environ, {}, clear=True):
            config = MCPClientConfig.from_env()
        self.assertTrue(config.enabled)
        self.assertTrue(config.command)
        self.assertEqual(config.args, ("-m", "mcp_lab.server"))
        self.assertEqual(config.timeout, 30.0)
        self.assertEqual(config.tool_prefix, "mcp_")

    def test_config_from_env_overrides(self):
        env = {
            "AGENT_MCP_ENABLED": "false",
            "AGENT_MCP_SERVER_ARGS": '["-m", "other.server"]',
            "AGENT_MCP_TIMEOUT": "5",
            "AGENT_MCP_TOOL_PREFIX": "remote_",
            "AGENT_MCP_ENV": '{"TOKEN": "x"}',
        }
        with patch.dict(os.environ, env, clear=True):
            config = MCPClientConfig.from_env()
        self.assertFalse(config.enabled)
        self.assertEqual(config.args, ("-m", "other.server"))
        self.assertEqual(config.timeout, 5.0)
        self.assertEqual(config.tool_prefix, "remote_")
        self.assertEqual(config.env, {"TOKEN": "x"})


class TestDynamicRegistration(unittest.TestCase):
    def tearDown(self):
        clear_dynamic_tools()

    def test_register_and_execute(self):
        tool = BaseTool(
            name="mcp_demo",
            description="一个用于测试的动态工具",
            input_schema={
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
            },
            handler=lambda data: f"echo:{data['value']}",
        )
        register_tools([tool])
        self.assertIn("mcp_demo", {schema["name"] for schema in TOOLS})

        result = execute_tool(SimpleNamespace(name="mcp_demo", input={"value": "ok"}))
        self.assertEqual(result, "echo:ok")

    def test_duplicate_name_rejected(self):
        tool = BaseTool(
            name="calculator",
            description="重复工具名称测试用例",
            input_schema={"type": "object", "properties": {}, "required": []},
            handler=lambda data: "x",
        )
        with self.assertRaises(ValueError):
            register_tools([tool])


@unittest.skipUnless(HAS_MCP, "mcp 未安装")
class TestMCPIntegration(unittest.TestCase):
    def test_connect_list_and_call(self):
        from ..tools.mcp_client import MCPToolManager

        manager = MCPToolManager(MCPClientConfig())
        self.addCleanup(manager.stop)

        tools = manager.start()
        self.assertIn("mcp_read_project_file", {tool.name for tool in tools})

        result = manager.call_tool(
            "read_project_file", {"path": "README.md", "max_lines": 2}
        )
        self.assertIn("README.md", result)
        self.assertIn("# SimonAgent", result)


if __name__ == "__main__":
    unittest.main()
```

---

## 5. 怎么运行

```bash
# 1. 安装依赖（如果已有可用的 Python 环境）
cd F:\develop\my_project\SimonAgent
python -m pip install -r requirements.txt

# 2. 从父目录启动 Agent
cd ..
python -m SimonAgent.agent
```

看到下面这行就说明 MCP 接上了：

```text
[MCP 已连接]: 注册 2 个工具
```

然后输入：

```text
请用 mcp_read_project_file 读取 README.md 的前 5 行
```

再用 `/trace 5` 看工具记录，应该能看到：

```text
OK  mcp_read_project_file({"path": "README.md", ...}) -> ...
```

---

## 6. 配置与边界

```dotenv
# 关闭 MCP，只用原生工具
AGENT_MCP_ENABLED=false

# 换成其他 stdio MCP Server
AGENT_MCP_SERVER_COMMAND=
AGENT_MCP_SERVER_ARGS=-m mcp_lab.server

# 给 Server 传环境变量（例如 API Key）
AGENT_MCP_ENV={"SOME_API_KEY":"..."}
```

当前实现：

- 单 Server、stdio；
- 工具名统一加 `mcp_` 前缀，避免和原生工具冲突；
- MCP 调用串行执行，单次超时默认 30 秒；
- 连接失败自动降级，不影响原生工具；
- 多 Server / HTTP 传输需要在这个适配器上继续扩展。

---

## 7. 测试

```bash
cd F:\develop\my_project
python -m unittest discover -s SimonAgent/tests -t .
```

当前共 **107 项测试**。没安装 `mcp` 时，真实连接测试会自动跳过，其余测试照常运行。

---

## 8. 本次改动清单

| 类型 | 文件 |
|---|---|
| 新增 | `tools/mcp_client.py`、`tests/test_mcp_client.py`、`mcp_lab/server.py`、`mcp_lab/__init__.py` |
| 修改 | `agent.py`、`tools/registry.py`、`tools/__init__.py`、`requirements.txt`、`.env.example`、`.gitignore`、`README.md` |
| 删除 | 学习文档、学习客户端、`.mcp.json` |

`core/`、`tools/builtin/` 和原有测试均未改动。
