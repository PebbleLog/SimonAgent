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
