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
