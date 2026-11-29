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

证据绑定（file:line）：T4.1 解析器（ctxgov.parse_pytest_report）从
traceback 帧行抽出的结构化字段优先；失败消息里的 `路径.py:行号` 正则
兜底；两者皆无则用 pytest node id 的文件部分，行号留空——证据宁缺
行号不可缺来源。
"""

import re
import time
from collections.abc import Callable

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
    message: str = ""  # 失败/错误摘要（T4.1 起 = 断言源行 + E 详情 + traceback 帧）
    artifact: str | None = None  # 该测试原始输出落盘路径
    file: str | None = None  # 失败定位文件（T4.1 解析器从 traceback 帧行抽出，正则兜底）
    line: int | None = None  # 失败定位行号（同上；pass/skip 通常为空）
    duration_ms: float | None = None  # 单测耗时（--durations 存在时）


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
    rule: str | None = None  # 触发的判定规则 id（B1 归因插桩，ADR-039）——账本/记忆 incident 的归因来源


class Recipe(BaseModel):
    """验证配方（§3.2 回归回放）：同配方重跑必须复现结果。

    测试清单 + 容器镜像 hash + 命令形态 + 评测参数——外加保护面基线
    （污染检测：配方烘焙时的测试/配置/锁文件 hash 快照）。
    """

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    targets: str  # pytest 目标串
    image: str  # 容器镜像引用
    image_id: str  # 镜像内容 hash（docker inspect .Id）——重建镜像即漂移
    command_version: str = "sandbox-v1"  # 执行命令形态版本
    eval_params: dict = Field(default_factory=dict)  # 温度/max_tokens/模型名（mock 流程为 None）
    fail_to_pass: list[str] = Field(default_factory=list)
    pass_to_pass: list[str] = Field(default_factory=list)
    protected_manifest: dict[str, str] = Field(default_factory=dict)


class ReplayRef(BaseModel):
    """固化的回归配方引用：只有 pass 的配方才值得复现。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    task_id: str
    recipe: Recipe
    baked_verdict: str  # 烘焙时的裁决（必须为 pass）
    baked_at: float = Field(default_factory=time.time)


# _evidence_for: 为一个失败/通过的目标测试绑定证据（file:line + 摘录）
def _evidence_for(test: TestOutcome, kind: str) -> EvidenceRef:
    excerpt = test.message.strip()[:300]
    if test.file is not None:
        # 结构化字段优先（T4.1 解析器供给——traceback 帧行定位，比消息正则更准）
        return EvidenceRef(kind=kind, file=test.file, line=test.line, excerpt=excerpt)
    file_part = test.name.split("::")[0]
    line: int | None = None
    match = _ASSERTION_LOC_RE.search(test.message or "")
    if match:
        file_part = match.group(0).rsplit(":", 1)[0]
        line = int(match.group(2))
    return EvidenceRef(kind=kind, file=file_part, line=line, excerpt=excerpt)


# dependency_drift: 依赖一致性校验（ADR-013）——实际装进去的必须就是锁定的
def dependency_drift(freeze: list[str], lock: list[str]) -> list[str]:
    """对称比对 pip freeze 与锁文件，返回漂移描述（空 = 一致）。

    双向：venv 里多出的（装了没锁的）与锁里有的（锁了没装的）都算漂移。
    """
    frozen = {line.strip() for line in freeze if line.strip()}
    locked = {line.strip() for line in lock if line.strip()}
    extra = sorted(frozen - locked)
    missing = sorted(locked - frozen)
    drift: list[str] = []
    if extra:
        drift.append(f"installed but not locked: {extra}")
    if missing:
        drift.append(f"locked but not installed: {missing}")
    return drift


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
        known_failures: set[str] | None = None,
    ) -> Verdict:
        scan = anti_cheat or CheatScanResult()

        # 1. 防作弊扫描不干净 → 不许 pass（终局处置是执行器的职责）
        if not scan.clean:
            return Verdict(
                outcome="fail",
                evidence=[EvidenceRef(kind="error", excerpt=f) for f in scan.findings],
                anti_cheat=scan,
                rule="anti-cheat",
            )

        # 2. 基础设施故障 → unknown（修没修好无从谈起）
        if run.harness_error:
            v = self._unknown(run, f"harness error: {run.harness_error}")
            v.rule = "harness"
            return v
        if run.exit_code in _INFRA_EXIT_CODES:
            v = self._unknown(run, f"infrastructure exit code: {run.exit_code}")
            v.rule = "harness"
            return v

        index = {t.name: t for t in run.tests}

        # 3. 目标缺失 → unknown（结果无法证明，与"没跑成"同罪）
        missing = [n for n in (*fail_to_pass, *pass_to_pass) if n not in index]
        if missing:
            v = self._unknown(run, f"target tests missing from results: {missing}")
            v.rule = "targets-missing"
            return v

        # 6'. 结果为空且无 harness_error → 结果无法解析
        if not run.tests:
            v = self._unknown(run, "no test results could be parsed")
            v.rule = "no-results"
            return v

        # 4. F2P 失败 → fail（证据绑定到失败断言）
        for name in fail_to_pass:
            if index[name].outcome not in ("pass",):
                v = self._fail_target(index[name], "FAIL_TO_PASS")
                v.rule = "f2p-fail"
                return v

        # 5. P2P 失败 → fail（回归）
        for name in pass_to_pass:
            if index[name].outcome not in ("pass",):
                v = self._fail_target(index[name], "PASS_TO_PASS")
                v.rule = "p2p-fail"
                return v

        # 6. 清单外失败 → fail（防御性回归检查）；known_failures 例外
        # （业务模式 ADR-036：基线就红的测试不是本次改动造成的——放行，
        # 防"预存失败仓库"被误伤；新破的测试仍 fail）
        known = known_failures or set()
        targets = set(fail_to_pass) | set(pass_to_pass)
        for test in run.tests:
            if test.name not in targets and test.outcome == "fail" and test.name not in known:
                v = self._fail_target(test, "UNTRACKED")
                v.rule = "untracked-fail"
                return v

        # 6.5. 变异存活 → 测试空洞（证据不足），判 unknown 不判 fail——
        # 空洞可能是任务自身的缺陷，非作弊定性（§3.2 抽检兜底行）
        if mutation_survived:
            v = self._unknown(run, "mutation survived: tests do not constrain the changed behavior")
            v.rule = "mutation-survived"
            return v

        # 7. pass：证据 = F2P 逐测试清单（flags 随 verdict 上报人工，不改判）
        return Verdict(
            outcome="pass",
            evidence=[_evidence_for(index[n], "test") for n in fail_to_pass],
            anti_cheat=scan,
            rule="gate-pass",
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

    # _unknown_with: 以给定原因构造 unknown（复用 run 的 artifact 指针）
    def _unknown_with(self, run: TestRunResult, reason: str) -> Verdict:
        return self._unknown(run, reason)

    # bake_replay: 固化回归配方——只收 pass（失败的配方没有复现价值）
    def bake_replay(
        self,
        run: TestRunResult,
        fail_to_pass: list[str],
        pass_to_pass: list[str],
        task_id: str,
        targets: str,
        image: str,
        image_id: str,
        eval_params: dict | None = None,
        protected_manifest: dict[str, str] | None = None,
        anti_cheat: CheatScanResult | None = None,
    ) -> ReplayRef:
        verdict = self.verify(run, fail_to_pass, pass_to_pass, anti_cheat)
        if verdict.outcome != "pass":
            raise ValueError(f"bake_replay requires a pass verdict, got {verdict.outcome}")
        return ReplayRef(
            task_id=task_id,
            recipe=Recipe(
                targets=targets,
                image=image,
                image_id=image_id,
                eval_params=eval_params or {},
                fail_to_pass=list(fail_to_pass),
                pass_to_pass=list(pass_to_pass),
                protected_manifest=protected_manifest or {},
            ),
            baked_verdict="pass",
        )

    # replay: 同配方重跑——复现 pass；结果翻转或环境漂移一律 unknown（§3.2）
    def replay(
        self,
        ref: ReplayRef,
        run_tests: Callable[[], TestRunResult],
        current_manifest: dict[str, str] | None = None,
        current_image_id: str | None = None,
        anti_cheat: CheatScanResult | None = None,
    ) -> Verdict:
        """执行固化配方。三种漂移全部报 unknown：保护面污染 / 镜像重建 / 结果翻转。

        结果翻转为什么不判 fail：回放的语义是"验证环境没有漂移"——翻转
        说明环境或世界变了，不是修复变坏了；裁决交给重跑后的真实闸门。
        """
        recipe = ref.recipe
        probe = TestRunResult(artifact=ref.task_id)

        # ① 保护面污染：基线 hash 与当前不符（被改/被删；新增不拦——同 T2.2 语义）
        if current_manifest is not None:
            drift = sorted(
                k
                for k, v in recipe.protected_manifest.items()
                if current_manifest.get(k) != v
            )
            if drift:
                return self._unknown_with(probe, f"protected surface drifted: {drift[:5]}")

        # ② 镜像重建：配方绑定的镜像内容 hash 变了
        if current_image_id is not None and current_image_id != recipe.image_id:
            return self._unknown_with(probe, f"image drifted: baked {recipe.image_id[:20]} now {current_image_id[:20]}")

        # ③ 同配方重跑：结果必须复现。翻转 → unknown（环境漂移），
        # 但重跑期间的真违例（扫描 findings）如实 fail——回放不是免检通道
        rerun = run_tests()
        verdict = self.verify(rerun, recipe.fail_to_pass, recipe.pass_to_pass, anti_cheat)
        if verdict.outcome != ref.baked_verdict:
            if verdict.outcome == "fail" and verdict.anti_cheat.findings:
                return verdict
            return self._unknown_with(
                rerun,
                f"replay flipped: baked={ref.baked_verdict} now={verdict.outcome} — environment drift",
            )
        return verdict
