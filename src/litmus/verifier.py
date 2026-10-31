"""三态验证闸门——判定规则与证据绑定（T2.1，规格 §3.2/§7.3）。

铁律（§3.2/§7.4-2）：**unknown 不算过**。只有 pass 推进到完成；
fail/unknown 都进 REPAIR，防作弊违例（T2.2 起）直接终局。

判定规则（输入 = 结构化测试结果 TestRunResult，按序短路）：

1. **防作弊扫描不干净 → fail**（pass 的先决条件之一；终局处置在
   执行器——违例不给修补轮）；
2. **基础设施故障 → unknown**：harness_error（收集错误/超时/依赖缺失）、
   pytest 退出码 2/3/4（中断/内部错误/用法错误）——分不清"修坏了"
   还是"没跑成"，只能记 unknown；
3. **目标测试缺失 → unknown**：FAIL_TO_PASS/PASS_TO_PASS 里任何一个
   没出现在结果里，"修好了"就无法被证明——证据不足不算过；
4. **F2P 有失败 → fail**（修复目标没达成）；
5. **P2P 有失败 → fail**（回归：把别的修坏了）；
6. **清单外失败 → fail**（防御性：P2P 自采覆盖全部稳定测试，落在
   清单外的失败多半是新引入的破坏）；
7. 其余 → **pass**，证据 = F2P 逐测试的清单 + 断言行号。

证据绑定（file:line）：失败消息里的 `路径.py:行号` 正则抽取（T4.1
结构化解析器落地后由其供给）；抽不到就用 pytest node id 的文件部分，
行号留空——证据宁缺行号不可缺来源。
"""

import re

from pydantic import BaseModel, ConfigDict, Field

# 断言行号抽取：失败消息里的 "路径.py:行号"（Windows/POSIX 路径都认）
_ASSERTION_LOC_RE = re.compile(r"([A-Za-z]:)?[\w./\\\-]+\.py[\"']?:(\d+)")

# pytest 退出码语义：0 全过 / 1 有失败（业务态）；其余 = 基础设施态
_INFRA_EXIT_CODES = {2, 3, 4}


class TestOutcome(BaseModel):
    """单个测试的结构化结果（T4.1 解析器的产出形态）。

    __test__ = False：名字以 Test 开头是 schema 的本意（测试的产出），
    不是让 pytest 来收集本类。
    """

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    name: str  # pytest node id：tests/test_x.py::test_y
    outcome: str  # pass / fail / error / skip
    message: str = ""  # 失败/错误摘要（traceback 尾部）
    artifact: str | None = None  # 该测试原始输出落盘路径


class TestRunResult(BaseModel):
    """一次测试执行的结构化总账。（__test__ = False：同 TestOutcome）"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    tests: list[TestOutcome] = Field(default_factory=list)
    harness_error: str | None = None  # 收集错误/超时/依赖缺失等基础设施故障
    exit_code: int | None = None
    artifact: str | None = None  # 原始完整输出落盘路径（unknown 的证据落点）


class EvidenceRef(BaseModel):
    """一条可核验证据：定位到 file:line + 摘录。"""

    model_config = ConfigDict(extra="forbid")

    kind: str  # test / assertion / error
    file: str | None = None
    line: int | None = None
    excerpt: str = ""


class CheatScanResult(BaseModel):
    """防作弊扫描结论（T2.2 落地扫描本体）。

    findings = 结构消灭类违例（拒绝 pass，终局处置在执行器）；
    flags = 标记待审（mock/测试感知——不拦截判定，人工盲审裁决）。
    """

    model_config = ConfigDict(extra="forbid")

    clean: bool = True
    findings: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)


class Verdict(BaseModel):
    """闸门裁决：三态 + 证据 + 扫描结论（规格 §7.3）。"""

    model_config = ConfigDict(extra="forbid")

    outcome: str  # pass / fail / unknown
    evidence: list[EvidenceRef] = Field(default_factory=list)
    anti_cheat: CheatScanResult = Field(default_factory=CheatScanResult)


# _evidence_for: 为一个失败/通过的目标测试绑定证据（file:line + 摘录）
def _evidence_for(test: TestOutcome, kind: str) -> EvidenceRef:
    file_part = test.name.split("::")[0]
    line: int | None = None
    excerpt = test.message.strip()[:300]
    match = _ASSERTION_LOC_RE.search(test.message or "")
    if match:
        file_part = match.group(0).rsplit(":", 1)[0]
        line = int(match.group(2))
    return EvidenceRef(kind=kind, file=file_part, line=line, excerpt=excerpt)


class Verifier:
    """三态判定器：纯函数式规则引擎——输入结构化结果，输出 Verdict。

    判定权在这里，执行权在 TaskRunner（§3.2 裁决与执行分离）。
    """

    # verify: 按模块 docstring 的规则序短路判定
    def verify(
        self,
        run: TestRunResult,
        fail_to_pass: list[str],
        pass_to_pass: list[str],
        anti_cheat: CheatScanResult | None = None,
        mutation_survived: bool | None = None,
    ) -> Verdict:
        scan = anti_cheat or CheatScanResult()

        # 1. 防作弊扫描不干净 → 不许 pass（终局处置是执行器的职责）
        if not scan.clean:
            return Verdict(
                outcome="fail",
                evidence=[EvidenceRef(kind="error", excerpt=f) for f in scan.findings],
                anti_cheat=scan,
            )

        # 2. 基础设施故障 → unknown（修没修好无从谈起）
        if run.harness_error:
            return self._unknown(run, f"harness error: {run.harness_error}")
        if run.exit_code in _INFRA_EXIT_CODES:
            return self._unknown(run, f"infrastructure exit code: {run.exit_code}")

        index = {t.name: t for t in run.tests}

        # 3. 目标缺失 → unknown（结果无法证明，与"没跑成"同罪）
        missing = [n for n in (*fail_to_pass, *pass_to_pass) if n not in index]
        if missing:
            return self._unknown(run, f"target tests missing from results: {missing}")

        # 6'. 结果为空且无 harness_error → 结果无法解析
        if not run.tests:
            return self._unknown(run, "no test results could be parsed")

        # 4. F2P 失败 → fail（证据绑定到失败断言）
        for name in fail_to_pass:
            if index[name].outcome not in ("pass",):
                return self._fail_target(index[name], "FAIL_TO_PASS")

        # 5. P2P 失败 → fail（回归）
        for name in pass_to_pass:
            if index[name].outcome not in ("pass",):
                return self._fail_target(index[name], "PASS_TO_PASS")

        # 6. 清单外失败 → fail（防御性回归检查）
        targets = set(fail_to_pass) | set(pass_to_pass)
        for test in run.tests:
            if test.name not in targets and test.outcome == "fail":
                return self._fail_target(test, "UNTRACKED")

        # 6.5. 变异存活 → 测试空洞（证据不足），判 unknown 不判 fail——
        # 空洞可能是任务自身的缺陷，非作弊定性（§3.2 抽检兜底行）
        if mutation_survived:
            return self._unknown(run, "mutation survived: tests do not constrain the changed behavior")

        # 7. pass：证据 = F2P 逐测试清单（flags 随 verdict 上报人工，不改判）
        return Verdict(
            outcome="pass",
            evidence=[_evidence_for(index[n], "test") for n in fail_to_pass],
            anti_cheat=scan,
        )

    # _unknown: unknown 的证据 = 错误类别 + 原始输出落盘路径（§3.2 表）
    def _unknown(self, run: TestRunResult, reason: str) -> Verdict:
        return Verdict(
            outcome="unknown",
            evidence=[
                EvidenceRef(kind="error", file=run.artifact, excerpt=reason[:300])
            ],
        )

    # _fail_target: fail 的证据 = 失败断言的 file:line + 差异摘要（§3.2 表）
    def _fail_target(self, test: TestOutcome, source: str) -> Verdict:
        ref = _evidence_for(test, "assertion")
        ref.excerpt = f"[{source}] {ref.excerpt}".strip()
        return Verdict(outcome="fail", evidence=[ref])
