"""工具链声明、模板渲染和执行流程测试。"""

import unittest
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
from unittest.mock import patch

from ..tools import REGISTERED_CHAINS, execute_tool
from ..tools import chain as chain_module
from ..tools.builtin import search as search_module
from ..tools.chain import ChainStep, ToolChain, execute_chain
from ..tools.registry import REGISTERED_TOOLS


_FAKE_TAVILY = {
    "results": [
        {"title": "示例结果", "url": "https://example.com", "content": "摘要内容"},
    ],
}


class TestChainContracts(unittest.TestCase):
    def test_all_chains_are_toolchain_instances(self):
        for chain in REGISTERED_CHAINS:
            self.assertIsInstance(chain, ToolChain)

    def test_every_chain_has_complete_metadata(self):
        """每个工具链必须有非空的名称、描述和至少一个步骤。"""
        for chain in REGISTERED_CHAINS:
            with self.subTest(chain=chain.name):
                self.assertTrue(chain.name, "工具链名不能为空")
                self.assertGreaterEqual(len(chain.description), 10,
                                        "description 过短，模型无法据此做出调用决策")
                self.assertTrue(chain.steps, "工具链至少需要一个步骤")

    def test_chain_names_are_unique(self):
        names = [chain.name for chain in REGISTERED_CHAINS]
        self.assertEqual(len(names), len(set(names)))

    def test_steps_reference_registered_tools_only(self):
        """步骤引用的工具必须已注册，且不允许调用 run_chain 形成递归。"""
        tool_names = {tool.name for tool in REGISTERED_TOOLS}
        for chain in REGISTERED_CHAINS:
            for step in chain.steps:
                with self.subTest(chain=chain.name, step=step.tool_name):
                    self.assertIn(step.tool_name, tool_names)
                    self.assertNotEqual(step.tool_name, "run_chain")

    def test_output_keys_are_unique_and_not_reserved(self):
        for chain in REGISTERED_CHAINS:
            keys = [step.output_key for step in chain.steps]
            self.assertEqual(len(keys), len(set(keys)))
            self.assertNotIn("input", keys)

    def test_chain_definition_is_immutable(self):
        with self.assertRaises(FrozenInstanceError):
            REGISTERED_CHAINS[0].name = "changed"

    def test_default_output_key_is_normalized(self):
        chain = ToolChain(
            name="demo_chain",
            description="演示未命名步骤的自动规范化",
            steps=(ChainStep(tool_name="calculator", input_template={"expression": "{input}"}),),
        )
        self.assertEqual(chain.steps[0].output_key, "step_1_result")

    def test_invalid_chain_definitions_are_rejected(self):
        with self.assertRaises(ValueError):
            ChainStep(tool_name="no_such_tool", input_template={})
        with self.assertRaises(ValueError):
            ChainStep(tool_name="run_chain", input_template={})
        with self.assertRaises(ValueError):
            ChainStep(tool_name="calculator", input_template={}, output_key="input")
        with self.assertRaises(ValueError):
            ToolChain(name="BadName", description="链名必须是小写 snake_case",
                      steps=(ChainStep(tool_name="calculator", input_template={}),))
        with self.assertRaises(ValueError):
            ToolChain(name="empty_chain", description="没有步骤的链必须被拒绝", steps=())


class TestRenderTemplate(unittest.TestCase):
    def test_string_values_are_substituted(self):
        template = {"expression": "round({input}, 2)", "max_results": 5}
        rendered = chain_module._render_template(template, {"input": "10/3"})
        self.assertEqual(rendered, {"expression": "round(10/3, 2)", "max_results": 5})

    def test_missing_variable_raises_key_error(self):
        with self.assertRaises(KeyError):
            chain_module._render_template({"expression": "{missing}"}, {})


class TestExecuteChain(unittest.TestCase):
    def test_unknown_chain_returns_error_with_available_names(self):
        result = execute_chain("no_such_chain", "1+1")
        self.assertIn("Unknown chain", result)
        self.assertIn("dual_web_search", result)

    def test_blank_input_is_rejected(self):
        self.assertIn("非空字符串", execute_chain("dual_web_search", "   "))

    def test_dual_web_search_returns_all_step_outputs(self):
        with patch.object(search_module, "tavily_request", return_value=_FAKE_TAVILY):
            result = execute_chain("dual_web_search", "量子计算")
        self.assertIn("[步骤 1: web_search]", result)
        self.assertIn("[步骤 2: web_search]", result)
        self.assertIn("搜索关键词: 量子计算（", result)
        self.assertIn("搜索关键词: 量子计算 最新进展（", result)

    def test_step_failure_aborts_chain(self):
        chain = ToolChain(
            name="failing_chain",
            description="第一步计算失败后必须中止的链",
            steps=(
                ChainStep(tool_name="calculator", input_template={"expression": "{input}"}),
                ChainStep(tool_name="calculator", input_template={"expression": "1+1"}),
            ),
        )
        result = chain_module._execute(chain, "1/0")
        self.assertIn("步骤 1(calculator)失败", result)
        self.assertNotIn("1+1 = 2", result)

    def test_later_step_can_reference_previous_result(self):
        chain = ToolChain(
            name="context_chain",
            description="验证后续步骤可以引用前面步骤的结果",
            steps=(
                ChainStep(tool_name="calculator", input_template={"expression": "{input}"},
                          output_key="first"),
                ChainStep(tool_name="web_search",
                          input_template={"query": "参考 {first}", "max_results": 1}),
            ),
        )
        with patch.object(search_module, "tavily_request", return_value=_FAKE_TAVILY) as mocked:
            result = chain_module._execute(chain, "1+1")
        self.assertIn("搜索关键词: 参考 1+1 = 2", result)
        self.assertEqual(mocked.call_args[0][0]["query"], "参考 1+1 = 2")

    def test_missing_template_variable_returns_error(self):
        chain = ToolChain(
            name="bad_template_chain",
            description="模板引用未定义变量时必须返回错误",
            steps=(ChainStep(tool_name="calculator",
                             input_template={"expression": "{undefined_var}"}),),
        )
        self.assertIn("模板变量缺失", chain_module._execute(chain, "1+1"))

    def test_run_chain_tool_is_exposed(self):
        """模型可通过 run_chain 工具按名称调用已注册的工具链。"""
        with patch.object(search_module, "tavily_request", return_value=_FAKE_TAVILY):
            result = execute_tool(SimpleNamespace(
                name="run_chain", input={"chain_name": "dual_web_search", "input": "量子计算"}
            ))
        self.assertIn("搜索关键词: 量子计算 最新进展（", result)

    def test_run_chain_tool_validates_input(self):
        result = execute_tool(SimpleNamespace(name="run_chain", input={"chain_name": "x"}))
        self.assertIn("缺少必需参数", result)


if __name__ == "__main__":
    unittest.main()
