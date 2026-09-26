"""工具链：把固定的多步工具调用打包成一次调用。"""

from __future__ import annotations

from dataclasses import dataclass
import re
from types import MappingProxyType, SimpleNamespace
from typing import Any

from .registry import REGISTERED_TOOLS, execute_tool

_CHAIN_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_REGISTERED_TOOL_NAMES = frozenset(tool.name for tool in REGISTERED_TOOLS)
# run_chain 是链的调用入口，允许出现在步骤里会形成无限递归。
_RECURSIVE_TOOL = "run_chain"


@dataclass(frozen=True, slots=True)
class ChainStep:
    """链中的一步：调用哪个工具、用模板构造入参、结果存入哪个上下文键。"""

    tool_name: str
    input_template: dict[str, Any]
    output_key: str = ""

    def __post_init__(self) -> None:
        """
        实例创建后自动执行，做运行时校验和清理。
        """
        tool_name = self.tool_name.strip()
        output_key = self.output_key.strip()

        if tool_name == _RECURSIVE_TOOL:
            raise ValueError("工具链步骤不能调用 run_chain，否则会无限递归")
        if tool_name not in _REGISTERED_TOOL_NAMES:
            raise ValueError(f"工具链引用了未注册的工具: {tool_name}")
        if not isinstance(self.input_template, dict):
            raise TypeError("input_template 必须是 dict，与工具入参形式一致")
        if output_key == "input":
            raise ValueError("output_key 不能使用保留键 'input'")

        object.__setattr__(self, "tool_name", tool_name)
        object.__setattr__(self, "output_key", output_key)


@dataclass(frozen=True, slots=True)
class ToolChain:
    """一个不可变的工具链定义：元数据和有序执行步骤。"""

    name: str
    description: str
    steps: tuple[ChainStep, ...]

    def __post_init__(self) -> None:
        """
        实例创建后自动执行，做运行时校验和清理。
        """
        name = self.name.strip()
        description = self.description.strip()

        if not _CHAIN_NAME_PATTERN.fullmatch(name):
            raise ValueError("工具链名必须是小写 snake_case，且不超过 64 个字符")
        if len(description) < 10:
            raise ValueError("工具链描述不能少于 10 个字符")
        if not self.steps:
            raise ValueError("工具链至少需要一个步骤")

        # 未命名的步骤统一规范化为 step_N_result，供后续步骤按名引用。
        normalized = tuple(
            step if step.output_key else ChainStep(
                tool_name=step.tool_name,
                input_template=step.input_template,
                output_key=f"step_{index}_result",
            )
            for index, step in enumerate(self.steps, 1)
        )
        output_keys = [step.output_key for step in normalized]
        if len(output_keys) != len(set(output_keys)):
            raise ValueError("工具链步骤的 output_key 不能重复")

        object.__setattr__(self, "name", name)
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "steps", normalized)


def _render_template(template: Any, context: dict[str, Any]) -> Any:
    """递归渲染模板：字符串值做 {变量} 替换，其余类型原样透传。"""
    if isinstance(template, str):
        return template.format(**context)
    if isinstance(template, dict):
        return {key: _render_template(value, context) for key, value in template.items()}
    return template


def _execute(chain: ToolChain, chain_input: str) -> str:
    """顺序执行链内步骤，返回全部步骤结果的拼接；任一步失败即中止。"""
    context: dict[str, Any] = {"input": chain_input}
    outputs = []
    total = len(chain.steps)
    print(f"[工具链 {chain.name}]: 开始执行 {total} 个步骤")

    for index, step in enumerate(chain.steps, 1):
        print(f"[工具链 {chain.name}] 步骤 {index}/{total}: {step.tool_name}")
        try:
            tool_input = _render_template(step.input_template, context)
        except KeyError as exc:
            return f"Error: 工具链 '{chain.name}' 步骤 {index} 模板变量缺失: {exc}"

        result = execute_tool(SimpleNamespace(name=step.tool_name, input=tool_input))
        if result.lstrip().startswith("Error:"):
            return f"Error: 工具链 '{chain.name}' 步骤 {index}({step.tool_name})失败: {result}"

        context[step.output_key] = result
        outputs.append(f"[步骤 {index}: {step.tool_name}]\n{result}")

    print(f"[工具链 {chain.name}]: 执行完成")
    return "\n\n".join(outputs)


def execute_chain(chain_name: str, chain_input: str) -> str:
    """按名称执行已注册的工具链，失败时返回可供模型理解的错误。"""
    chain = _CHAINS_BY_NAME.get(chain_name.strip() if isinstance(chain_name, str) else "")
    if chain is None:
        available = ", ".join(_CHAINS_BY_NAME) or "(无)"
        return f"Error: Unknown chain '{chain_name}'，可用链: {available}"
    if not isinstance(chain_input, str) or not chain_input.strip():
        return "Error: 工具链输入必须是非空字符串"
    return _execute(chain, chain_input.strip())


# 声明式工具链表：新增内置链只需增加一个 ToolChain，步骤工具复用现有注册表。
REGISTERED_CHAINS: tuple[ToolChain, ...] = (
    ToolChain(
        name="dual_web_search",
        description="对同一主题从两个角度做网络搜索，一次返回两组结果",
        steps=(
            ChainStep(tool_name="web_search", input_template={"query": "{input}"}),
            ChainStep(tool_name="web_search", input_template={"query": "{input} 最新进展"}),
        ),
    ),
)

_chain_names = [chain.name for chain in REGISTERED_CHAINS]
if len(_chain_names) != len(set(_chain_names)):
    raise ValueError("工具链名称不能重复")

_CHAINS_BY_NAME = MappingProxyType({chain.name: chain for chain in REGISTERED_CHAINS})
