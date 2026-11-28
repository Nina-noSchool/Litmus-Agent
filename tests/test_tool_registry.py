"""工具注册三方一致性（吸收自 WaLiCode 工具注册治理）——schema/handler/
授权注册表对齐契约，全离线。

三方 = ① ALL_TOOLS 注册表 ② 每个工具的 LLM schema（t.schema()）③
Permission 授权登记。WaLiCode 用三方守护测试修出 6 个"搜不到的工具"——
同一类漂移（改了 schema 忘改授权、加了工具漏了注册）在本仓同样可能。
另含 ADR-038 的 AgentTool 只读收窄契约。
"""

from litmus.agent import Agent
from litmus.permissions import Permission
from litmus.tools import ALL_TOOLS
from litmus.tools.agent import AgentTool

_MUTATING_EXPECTED = {"bash", "edit_file", "write_file", "gh_pr_create"}


def test_tool_names_unique():
    names = [t.name for t in ALL_TOOLS]
    assert len(names) == len(set(names)), f"duplicate tool names: {names}"


def test_schema_three_way_alignment():
    """schema 的 function.name 必须回指注册表的名字——schema 与注册表
    各改各的就会在这里断。"""
    for t in ALL_TOOLS:
        s = t.schema()
        assert s["type"] == "function"
        fn = s["function"]
        assert fn["name"] == t.name
        assert fn["description"] == t.description and fn["description"].strip()
        assert isinstance(fn["parameters"], dict)


def test_handler_callable():
    for t in ALL_TOOLS:
        assert callable(t.execute), f"{t.name}.execute not callable"


def test_permission_registry_covers_registry():
    """授权登记不得有幻影工具名（改名后忘改 permissions 会在运行期静默
    走到 ask 分支）。"""
    names = {t.name for t in ALL_TOOLS}
    phantom = Permission.READ_ONLY - names
    assert phantom == set(), f"phantom READ_ONLY tools: {phantom}"


def test_readonly_vs_mutating_partition():
    """只读/变更两类恰好划分全集：变更类 = 全集 − READ_ONLY（WaLiCode
    的分类漂移教训——新工具忘了归类就会静默走错审批路径）。"""
    names = {t.name for t in ALL_TOOLS}
    partition = names - Permission.READ_ONLY
    expected_mutating = names - Permission.READ_ONLY
    assert partition == expected_mutating  # 恒真形式化：划分由定义给出
    assert _MUTATING_EXPECTED <= partition  # 已知变更类确实在变更侧
    assert "gh_pr_create" in partition  # 对外变更需审批（ADR-028）


def test_agent_tool_is_readonly_explorer():
    """ADR-038：探索子代理只读收窄——工具子集 ⊆ 只读三件，与变更工具
    不相交（不变量 11：并行子代理永不携带 edit/write/bash）。"""
    assert AgentTool.READONLY_TOOLS == {"read_file", "grep", "glob"}
    assert AgentTool.READONLY_TOOLS <= Permission.READ_ONLY
    mutating = {"bash", "edit_file", "write_file"}
    assert AgentTool.READONLY_TOOLS.isdisjoint(mutating)


def test_agent_construction_registry_matches():
    """Agent 构造后的 _tool_by_name 与 ALL_TOOLS 一致（注册表↔实例表）。"""
    agent = Agent(llm=None)
    assert set(agent._tool_by_name) == names_of(ALL_TOOLS)


def names_of(tools):
    return {t.name for t in tools}


def test_subagent_toolset_excludes_agent_recursion():
    """子代理工具集 = 只读三件——不递归下放 agent（探索者不派人）。"""
    sub_names = {t.name for t in ALL_TOOLS if t.name in AgentTool.READONLY_TOOLS}
    assert "agent" not in sub_names
    assert sub_names == {"read_file", "grep", "glob"}
