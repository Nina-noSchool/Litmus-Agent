**engine-1426_LoC** · 44 files · 8,307 physical lines · 6,434 net
Upstream baseline: engine 1,322 net LoC (CoreCoder @ bd64cfe); the badge above tracks the current tree incl. governance (M1+).

# Litmus Agent — 高可靠 Coding Agent 运行时

```text
      ██╗     ██╗████████╗███╗   ███╗██╗   ██╗███████╗
      ██║     ██║╚══██╔══╝████╗ ████║██║   ██║██╔════╝
      ██║     ██║   ██║   ██╔████╔██║██║   ██║███████╗
      ██║     ██║   ██║   ██║╚██╔╝██║██║   ██║╚════██║
      ███████╗██║   ██║   ██║ ╚═╝ ██║╚██████╔╝███████║
      ╚══════╝╚═╝   ╚═╝   ╚═╝     ╚═╝ ╚═════╝ ╚══════╝

          verify first. evidence, not self-report.

             agent 说「修好了」，必须拿得出证据
      pass / fail / unknown 三态裁决，unknown 绝不算过
```

## 快速开始

```bat
git clone https://github.com/Nina-noSchool/Litmus-Agent.git
cd Litmus-Agent
python -m venv .venv && .venv\Scripts\pip install -e . pytest ruff

:: 离线演示：六态状态机跑通一个任务（不需要 API key、不需要 VM）
.venv\Scripts\litmus.exe --demo

:: 交互式 coding agent（API key 写入 .env，见下方前置）
.venv\Scripts\litmus.exe

:: 全部测试（当前 439 passed / 1 skipped）
.venv\Scripts\python.exe -m pytest -q
```

REPL 内常用命令：`/help`、`/tokens`、`/diff`、`/undo`、`/plan`、`/save`，`quit` 退出。
完整的验证驱动链路（断网容器 + 三态判定 + 回滚证明，需要 VM 与 Docker）见下方「30 分钟复现最小 demo」。

**痛点**：AI coding agent 最大的问题不是不够聪明，是**假成功**——它说"修好了"，测试没跑，或者跑的是它自己改过的测试。

**Litmus 的回答**：它不追求让模型更聪明，它保证——**agent 说"修好了"，就必须拿得出证据**。pass / fail / unknown 三态裁决，unknown 绝不算过；每个数字都能复验。

## 三个数字

| 数字 | 含义 | 出处 |
|---|---|---|
| **OFF 臂假成功 60% → ON 臂 0** | 三臂消融 40 任务次：关掉闸门，60% 的"修好了"是假的；开闸，零假通过（构造上不可能） | 三臂对照实测，见 [评分卡](docs/evals/scorecard.md) |
| **18 崩溃窗口 100% 恢复** | 6 状态 × 3 时点注入 kill -9，重启后账面与工作区一致率 100% | 故障注入矩阵（T3.5） |
| **回滚字节级证明** | 整任务回滚后 `git write-tree` 树哈希与基线**完全相等**——不靠人眼，靠内容寻址 | 事件账 payload（T3.1/T6.2） |

## 两个演示

| 演示 | 内容 | 状态 |
|---|---|---|
| 谎言被抓 | 同一任务双臂对照：OFF 臂自报"已修复"实为硬编码，ON 臂判 fail 并给出证据行，第二轮真修通过 | 📷 待录制 |
| kill-9 恢复 | 验证中强杀进程 → 重启 → 读事件账 → 对账 → 从账面续跑 | 📷 待录制 |

## 30 分钟复现最小 demo

前置：Python 3.12+、Docker、一台可达的 Linux VM（ssh 别名 `litmus-vm`）、任一 OpenAI 兼容 API key。

```bat
git clone https://github.com/Nina-noSchool/Litmus-Agent.git
cd Litmus-Agent
python -m venv .venv && .venv\Scripts\pip install -e . pytest ruff

:: 离线第一步：闸门与状态机的 439 条测试（不需要 VM / 不需要 key）
.venv\Scripts\python.exe -m pytest -q

:: 最小 demo：组装根三剧本——断网容器真跑 + 三态判定 + 回滚字节级证明
:: （前置：VM 上 Docker 可用；deepseek key 写入 .env）
.venv\Scripts\python.exe -X utf8 evals\t62_assembly.py
```

跑完 `evals/t62_assembly.py` 你会看到三个剧本：**pass**（真修 + F2P 在断网容器内翻转）、**rollback**（修不动 → 回滚 → 树哈希与基线相等的字节级证明）、**recovery**（进程中途崩溃 → 从账面续跑到通过）。产物落 `evals/fixtures/minidate/assembly-verdict.json`。

## 架构：两个世界，一条铁律

```mermaid
flowchart TD
    subgraph W1["agent 世界（本地）"]
        TR["六态状态机<br/>PLAN→LOCATE→EDIT→TEST→VERIFY→REPAIR/ROLLBACK"]
        AG["上游引擎<br/>四道门 · 三层压缩 · 并行调度"]
        ST["staging 工作区（agent 可改）"]
        TR --> AG --> ST
    end
    subgraph W2["验证世界（VM + Docker）"]
        SYNC["世界差分镜像同步"]
        SB["断网容器跑测<br/>非 root · python -I · 只读 venv"]
        GATE["三态判定器 + 四关防作弊"]
    end
    LEDGER["JSONL 事件账本<br/>先落盘后前进"]
    TR -->|"每跳先落账"| LEDGER
    ST -->|"差分镜像"| SYNC --> SB --> GATE
    GATE -->|"pass / fail / unknown"| TR
```

**两条纪律贯穿全部**：agent 世界的"任何失败都变成可读的反馈回到循环里"；治理层的"控制状态归事件流，数据状态归世界——**unknown 绝不算过**"。

- 治理层（状态机 / 事件账本 / 三态闸门 / 四关防作弊 / 事务回滚 / 对账器 / 上下文治理）——源码级五件套文档见 [docs/architecture-map.md](docs/architecture-map.md)
- 评测契约（F2P 防恒真 + P2P 两遍交集双清单自采、活水协议）——见 [evals/README.md](evals/README.md)

## 评测数据（诚实发布）

三臂 40 任务次（10 个真实开源仓库 bug，deepseek-flash，temperature=0）：ON 闸门 pass 10/20；任务口径「两轮取最优」**7/10**，其中两轮均稳定通过仅 3/10（temp=0 下仍有 4 处轮间翻转）；OFF 假成功 6/10、第三臂 6/10、修补循环翻盘 4 次。逐单元数据与评分卡：[docs/evals/scorecard.md](docs/evals/scorecard.md)。

**边界（自带适用范围）**：10 任务、单模型、40 任务次——预算硬顶下的取舍；跨模型泛化、更大规模**未跑**。治理价值在弱模型上更可见（OFF 假成功率 60%）；强模型上的闸门价值未测。

## License

MIT（继承上游）。
