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
