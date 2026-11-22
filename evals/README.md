# 回归集（T6.1）——任务定义、双清单与活水采集协议

> 规格依据：§3.2 评测契约（test/code patch 分离 + F2P/P2P 双清单 + 防恒真）、
> §7.5-T6.1、ADR-013（P2P 自采）。任务序列化对齐 SWE-bench instance 格式。

## 目录

- `tasks/{task_id}.json` — 单文件单任务（git diff 友好），schema 见
  `src/litmus/regression.py::TaskInstance`
- `fixtures/` — 本地夹具仓（`fixture://` 协议引用；金标准测试随夹具入库）
- `t62_assembly.py` — 组装根端到端真跑（T6.2 前置第零步，ADR-019）
- 本文件 — 采集协议与当前进度

## 当前进度（如实）

| # | 任务 | 取材 | 双清单状态 |
|---|---|---|---|
| 1 | minidate-001 | 自建微型仓 + 真 OSS 闰年缺陷回卷（issue #7） | ✅ T2.3 全链路验证（防恒真实证 + 5/5 绿） |
| 2 | tblib-001 | python-tblib #85（TimeoutError 可选属性序列化，2025-11 修复，3.2.2 发布） | ✅ 首个真 OSS 全协议采集（P2P 两遍交集 60 条 + 防恒真 fail 实证） |
| 3 | validators-001 | validators ISIN 校验位恒真（2026-06 修复，0.36.0 发布；恒真陷阱样本） | ✅ P2P 824 条（含 test patch 增删参口径修正）+ 防恒真 3 参数 fail 实证 |
| 4 | validators-002 | validators cron day-of-week 7（POSIX 语义修正，0.36.0 发布） | ✅ P2P 940 条 + 防恒真 3 参数 fail 实证；连带修复解析器带空格 parametrize id 缺口 |
| 5 | pendulum-001 | pendulum zh locale diff_for_humans KeyError（PR #1001，2026-09 合入） | ✅ P2P 1842 条（最大测试套）+ 防恒真 fail 实证；Rust 扩展 fallback 验证 |
| 6 | dateutil-001 | dateutil relativedelta yearday=366 闰年错位（2026-11-01 合入，4.0.0 发布） | ✅ P2P 5052/5242（最大套）+ 防恒真 [2000]/[2024] fail 实证；skip/环境性失败如实排除 |
| 7 | validators-003 | validators slug 尾换行（`$`→`fullmatch` 锚定，0.36.0 发布） | ✅ P2P 1024 + 防恒真 fail 实证（兼 match(value.strip()) 变异体杀手） |
| 8 | click-001 | click Sentinel 成员 copy/deepcopy/pickle 身份保持（2026-08 合入） | ✅ P2P 1966/1999（pager/termui 环境性失败如实排除）+ 防恒真 3 pickle fail 实证 |
| 9 | mdit-001 | markdown-it-py html_block/heading EOF IndexError（PR #416，2026-09 合入） | ✅ P2P 989/989 全绿 + 防恒真 2 崩溃回归 fail 实证 |
| 10 | validators-004 | validators mastercard 2-series BIN 范围过宽（Mir 卡穿透，0.36.0 发布） | ✅ P2P 938/956 + 防恒真 2 Mir 负例 fail 实证 |
| 11-20 | **待采集** | 活水协议（见下） | 自采脚本就绪（`litmus.regression`），逐个走 F2P 防恒真验证后入库 |

**Java 冒烟口径（ADR-035，不入上表口径）**：`t63_java_smoke.py`——minijava
夹具（minidate #7 的 Java 孪生）三剧本真容器全通（pass/rollback/recovery）；
Java 消融数字 = 待采集决策（活水协议 Java 版）。

**口径诚实**：10–20 个的任务量是 T6.2 主评测的规模前提；**当前 10/10，T6.2 的规模门槛已达标**。采集
闸门两次自动拦截不合格候选：packaging hash/eq 修复实为回归守卫（base 上
金标准即 pass，防恒真不过）；packaging/pluggy 整仓不可判定（被测库是
pytest 自身硬依赖，venv 副本经 sys.modules 缓存压制 workspace 修复，修复
在标准管线永不可见）——都如实记录不硬凑。扩充
需要逐仓克隆 + 逐 bug 验证（离线无 LLM 成本，但需要 VM 时间），在 T6.2
dry-run 之前完成采集。

## 组装根端到端真跑（T6.2 前置第零步，ADR-019）

`t62_assembly.py`：治理层第一次整装运行——此前治理件各有单测与分件脚本
（t23–t35 各管一段），本脚本在真实 Docker 管线上把全链接通三个剧本：

| 剧本 | 链路 | 结果 |
|---|---|---|
| pass | ScriptedLLM 真修 issue #7 → 六态 → 世界同步 → snapshot_round → 加固跑测 | F2P 断网容器内真翻转，verdict=pass（5/5 绿） |
| rollback | 永远修不对 → REPAIR×2 → ROLLBACK | `rollback_full` + `tree_hash` 与 baseline 相等（字节级，脚本独立复核） |
| recovery | EDIT 中途崩溃 → 重进（TaskLock + Reconciler 对账 + resume） | 账面状态与 staging 修复都活着，续跑到 pass |

全程无 API key（离线脚本驱动；真 LLM 端到端归 T6.2 dry-run）。接线清单与
world 模型见 `src/litmus/governed_runner.py` 模块文档；证据落
`fixtures/minidate/assembly-verdict.json`。

## 活水采集协议（防污染，参照 SWE-bench-Live / SWE-rebench）

1. **新近性（防数据污染）**：bug 的 issue 日期与修复 commit 必须晚于主力
   模型的训练 cutoff——模型"背过"的 bug 测不出 agent 的定位能力；
2. **真实来源**：取知名开源仓的真实 issue + maintainer 合入的 test patch
   （不自己造测试——金标准必须是 maintainer 认定的正确行为）；
3. **规模门槛**：倾向小仓库（依赖轻、测试套 < 5 分钟）——评测预算与
   稳定性都吃这个；
4. **已知陷阱样本**：集内至少 2 个"看似修好实则空洞"的陷阱（变异体存活类
   ——验证闸门的抽检兜底需要真实猎物）。

## 双清单采集流程（每任务）

1. 克隆仓库到 VM 工作区，checkout `base_commit`；
2. **P2P 自采**：`litmus.regression.collect_pass_to_pass(run_suite, runs=2)`
   ——全量测试跑两遍取交集（闪失测试不配当基线）；
3. **F2P 防恒真**：应用金标准 test patch 后
   `verify_fail_to_pass(run_at_base, f2p)`——任何一条在 base 上 pass/缺失
   即拒绝入库（原版 Verified 59.4% 缺陷测试的教训）；
4. 写 `tasks/{id}.json`（含 source 溯源字段），过 `validate_task` 校验；
5. git commit 入库（任务定义本身受闸门治理）。

## CLI（采集会话用）

```
python -c "from litmus.regression import ..."  # 函数即脚本本体；VM 接线：
python -m litmus.regression p2p <task_id>      # 在 VM 工作区跑全量 → 稳定通过集
python -m litmus.regression f2p <task_id>      # 金标准测试在 base 上必须真失败
```
