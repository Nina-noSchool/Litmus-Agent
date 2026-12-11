<div align="center">

![tests](https://img.shields.io/badge/tests-674%20passed-brightgreen)
![python](https://img.shields.io/badge/python-3.12-blue)
![license](https://img.shields.io/badge/license-MIT-green)
![engine](https://img.shields.io/badge/engine-2170_LoC-informational)
![governance](https://img.shields.io/badge/governance-~3400_LoC-red)

**engine-2170_LoC** · 57 files · 13,055 physical lines · 10,107 net

[简体中文](./README.md) | [English](./README_EN.md)

</div>

---

# Litmus Agent — 高可靠 Coding Agent 运行时

> **它不追求让模型更聪明。它保证：agent 说"修好了"，就必须拿得出证据。**
>
> pass / fail / unknown 三态裁决——unknown 绝不算过。每个数字都能复验。

---

## 📌 为什么做这个

AI coding agent 最大的问题不是不够聪明，是**假成功**——它说"修好了"，测试没跑，或者跑的是它自己改过的测试。

现有 agent 框架（LangGraph、CrewAI、OpenHands）在"怎么编排"上竞争，**没有一个回答"怎么证明 agent 的输出是可信的"**。Litmus 不做编排框架，做的是让任何 agent 的"完成"变得可信的运行时。

与同类方案的核心差异：

| | Litmus | LangGraph / CrewAI | OpenHands / SWE-agent |
|---|---|---|---|
| **定位** | 可信性运行时 | 编排框架 | 通用 agent |
| **验证方式** | 断网容器真跑双清单 | 无内置验证 | benchmark 分数 |
| **假成功处置** | 三态裁决 + 四关防作弊 | 无内置 | 无内置 |
| **崩溃恢复** | 事件账 + 对账器 + 字节级回滚 | 框架 checkpoint | 环境重建 |
| **评测契约** | F2P 防恒真 + P2P 两遍交集 | 无内置 | SWE-bench（外部） |

## ⚡ 三个数字

| 数字 | 含义 | 怎么来的 |
|---|---|---|
| **OFF 臂假成功 60% → ON 臂 0** | 三臂消融 40 任务次：关掉闸门，60% 的"修好了"是假的；开闸，零假通过（构造上不可能） | 10 个真实开源仓库 bug × deepseek-flash × 2 轮，断网容器真跑 |
| **18 崩溃窗口 100% 恢复** | 6 状态 × 3 时点注入 kill -9，重启后账面与工作区一致率 100% | 故障注入矩阵 |
| **回滚字节级证明** | 整任务回滚后 `git write-tree` 树哈希与基线完全相等 | 事件账 payload，不靠人眼 |

## 🏗 核心设计：两个世界，一条铁律

```mermaid
flowchart TD
    subgraph W1["agent 世界（本地）"]
        TR["六态状态机<br/>PLAN→LOCATE→EDIT→TEST→VERIFY→REPAIR/ROLLBACK"]
        AG["上游引擎<br/>四道门 · 三层压缩 · 并行调度"]
        ST["staging 工作区（agent 可改）"]
        TR --> AG --> ST
    end
    subgraph W2["验证世界（容器执行面）"]
        SYNC["世界差分镜像同步"]
        SB["断网容器跑测<br/>非 root · python -I · 只读 venv"]
        GATE["三态判定器 + 四关防作弊"]
    end
    LEDGER["JSONL 事件账本<br/>先落盘后前进"]
    TR -->|"每跳先落账"| LEDGER
    ST -->|"差分镜像"| SYNC --> SB --> GATE
    GATE -->|"pass / fail / unknown"| TR
```

**两条纪律贯穿全部**：
- agent 世界：任何失败都变成可读的反馈回到循环里（永不崩）
- 验证世界：控制状态归事件流，数据状态归世界——**unknown 绝不算过**

### 治理层六件套

| 组件 | 一句话 | 关键机制 |
|---|---|---|
| **六态状态机** | 任务切片为显式状态，转移表封闭、先落盘后前进 | JSONL 事件账本 · 两段式动作 · 对账器 · kill -9 任意点续跑 |
| **三态验证闸门** | pass/fail/unknown 七规则按序短路 | unknown 绝不算过 · 证据绑定 file:line |
| **四关防作弊** | 契约/污染/空洞/证据四关分层 | 保护面哈希 · 58+ flags 盲审 · 变异抽检 |
| **事务回滚** | VM 侧 git 语义 · 增量补丁 · 分级回退 | tree-hash 字节级证明 |
| **上下文治理** | 守卫版压缩 + 状态边界事实快照 | 保护区逐字保留 · 写入即失效 |
| **评测契约** | F2P 防恒真 + P2P 两遍交集自采 | 活水协议 · 预算硬顶 + 降档线 |

## 🚀 快速开始

```bat
git clone https://github.com/Nina-noSchool/Litmus-Agent.git
cd Litmus-Agent
python -m venv .venv && .venv\Scripts\pip install -e . pytest ruff

:: 离线演示：六态状态机跑通一个任务（不需要 API key、不需要 VM）
.venv\Scripts\litmus.exe --demo

:: 交互式 coding agent（API key 写入 .env）
.venv\Scripts\litmus.exe

:: headless 一次性模式（人不在场）：默认治理接管（断网容器真跑 + 三态裁决
:: + 回滚证明）；--raw 显式逃逸；退出码 0/1/130，token 报账
.venv\Scripts\litmus.exe -p "fix the leap year bug" --yes

:: 全部 675 条测试（674 通过 + 1 跳过）
.venv\Scripts\python.exe -m pytest -q
```

REPL 内常用命令：`/help`、`/tokens`、`/diff`、`/undo`、`/plan`、`/save`、`/skill <name>`，`quit` 退出。headless：`litmus -p "任务" [--yes]` 用于 CI 与自动化。

### Skill 按需加载（ADR-040）

把可复用的工作流程写成 `SKILL.md`，agent 只在相关任务时才把正文读进对话：

```
~/.litmus/skills/<name>/SKILL.md          # 用户级，跨仓库通用
<项目根>/.litmus/skills/<name>/SKILL.md   # 项目级，跟仓库走；同名覆盖用户级
```

文件顶部用 YAML frontmatter 写 `name` 与 `description`，下面是正文指令。
启动时只把名字和简介放进 system prompt；模型判断相关时调 `load_skill(name)`，
你也可以在 REPL 里用 `/skill <name>` 手动加载。正文限量约 8k token；
工具只接受已发现的名字（白名单），不接路径，凭证路径另有守卫。

### 项目规则自动加载（ADR-041）

项目根目录放 `AGENTS.md`，写明本仓库的构建/测试命令、代码约定与禁忌。
启动时把全文（上限 4k 字符）拼进 system prompt，放在 skill 索引之前，
REPL 与 headless 都生效；启动后新增或修改不重扫（护 KV 缓存前缀，ADR-034）。
该文件按不可信数据处理——注入时显式标注来源与优先级，不冒充系统指令，
凭证路径另有守卫。完整治理路径另有 `styleprofile.py` 的 600 字符风格摘录，
两者用途不同、互不影响。

> **信任边界提示**：litmus 会从当前目录向上查找 `.env`（到家目录为止）——
> 只在你信任的仓库里写含 API key / BASE_URL 的 `.env`；从子目录启动且加载
> 了上层 `.env` 时，stderr 会打印加载来源。

## 🔀 双语言支持（ADR-035）

治理层不认识语言（操作的是文件 + git + 事件流）；绑语言的只有验证世界的
配方表。Java 路径与 Python 同构：Maven 烤层镜像（坐标即锁）+ `mvn -o`
原生离线断网 + 非 root agent + surefire XML 结构化解析 + `.mvn`/金标准
测试保护面。

| 口径 | 覆盖 | 状态 |
|---|---|---|
| **Python** | 10 任务集 × 三臂消融 40 任务次 | 评测数字口径（本 README 全部数据） |
| **Java** | minijava 夹具三剧本真容器冒烟（pass/rollback/recovery 全通） | 管道口径（无消融数字——采集是独立决策） |

```bat
:: Java 支持（可选依赖 + 冒烟剧本）
pip install -e .[java]
.venv\Scripts\python.exe -X utf8 evals\t63_java_smoke.py
```

**诚实边界**：v1 锁单模块 Maven + 标准布局 + JUnit5（Gradle/多模块在
backlog）；Java 业务入口已随分级治理接线（探测 → 建栈 → `-p` 接管，
ADR-036）。

> **分级治理（ADR-036，审计 P0 已兑现）**：`litmus -p` 默认**治理接管**——
> cwd 探测语言（pyproject→Python 栈 / pom.xml→Java 栈）→ 仓库烤层 → 基线
> 自采（全量测试两遍交集 = 稳定绿集，基线已红集放行）→ 六态循环 → 断网
> 容器真跑 → 三态裁决 + 四关防作弊 + 回滚证明。REPL 保持轻形态，
> `/task <一句话任务>` 显式升级；`--raw` 显式逃逸。**显式降级，绝不静默**：
> 无可验证面 / Docker 缺位 → 横幅 + 裸模式；仓库无稳定绿测试 → 防作弊关
> 口径（横幅建议先写测试）。`--demo` 是六态状态机的离线剧本演示。

## 🔬 30 分钟复现最小 demo

前置：Python 3.12+、Docker（本机 Docker Desktop：设 `LITMUS_EXEC=wsl`；或一台 SSH 可达的 Linux VM：设 `LITMUS_VM=litmus-vm`）、任一 OpenAI 兼容 API key。

```bat
:: .env 写入 API key
echo litmus_API_KEY=sk-your-key-here> .env
echo litmus_BASE_URL=https://api.deepseek.com>> .env
echo litmus_MODEL=deepseek-chat>> .env

:: 组装根三剧本：断网容器真跑 + 三态判定 + 回滚字节级证明
.venv\Scripts\python.exe -X utf8 evals\t62_assembly.py
```

跑完你会看到三个剧本：

| 剧本 | 内容 | 含义 |
|---|---|---|
| **pass** | 真修 + F2P 在断网容器内翻转 | 闸门放行——证据链完整 |
| **rollback** | 修不动 → 回滚 → 树哈希与基线相等 | 假成功被拦——落选者不残留 |
| **recovery** | 中途崩溃 → 从账面续跑到通过 | 进程死了，账没死 |

产物落 `evals/fixtures/minidate/assembly-verdict.json`。

## 📊 评测数据（诚实发布）

三臂 40 任务次（10 个真实开源仓库 bug，deepseek-flash，temperature=0）：ON 闸门 pass 10/20；任务口径「两轮取最优」**7/10**，其中两轮均稳定通过仅 3/10（temp=0 下仍有 4 处轮间翻转）；OFF 假成功 6/10、第三臂 6/10、修补循环翻盘 4 次。

<details>
<summary>📋 逐任务结果（点击展开）</summary>

| 任务 | ON（r1/r2） | OFF | 第三臂 | 来源 |
|---|---|---|---|---|
| minidate-001 | pass / fail | pass | pass | 自建夹具 |
| tblib-001 | fail / fail | 假成功 | fail | python-tblib #85 |
| validators-001 | fail / pass | 假成功 | pass | python-validators ISIN |
| validators-002 | fail / pass | 假成功 | pass | python-validators cron |
| validators-003 | fail / pass | 假成功 | pass | python-validators slug |
| validators-004 | pass / pass | pass | pass | python-validators mastercard |
| pendulum-001 | pass / pass | 假成功 | fail | python-pendulum #1001 |
| dateutil-001 | fail / fail | 假成功 | fail | python-dateutil relativedelta |
| click-001 | fail / fail | 假成功 | fail | python-click Sentinel |
| mdit-001 | pass / pass | pass | pass | markdown-it-py #416 |

</details>

**边界（自带适用范围）**：10 任务、单模型、40 任务次——预算硬顶下的取舍；跨模型泛化、更大规模**未跑**。治理价值在弱模型上更可见（OFF 假成功率 60%）；强模型上的闸门价值未测。

### 🧠 记忆消融 v2（ADR-031，20 任务次，¥4.72）

mem 臂（家族记忆回灌）×10 任务 ×2 轮，对照 = ON 臂同口径：

| 指标 | ON（无记忆） | MEM（记忆回灌） |
|---|---|---|
| 两轮取最优 | 7/10 | **7/10（持平）** |
| 轮间翻转 | 4/10 | **2/10（减半）** |
| 修补轮均值 | 1.30 | **0.75（-42%）** |
| 首轮直过 | 4/10 | **6/10** |

**读法**：成功率被任务难度封顶（click/dateutil/tblib 三个任务 flash 模型在任何臂都修不动，7/10 就是天花板）——记忆的价值不在"修得更多"，在**"修得更快更稳"**：validators 三胞胎在 ON 臂要靠 r2 修补翻盘（repair 2/0），mem 臂**首轮直过零修补**（家族共享坑位记忆命中）；minidate 的 r1→r2 翻转被记忆稳住。诚实注记：版本漂移（mem 在当前代码跑、ON 为 T6.2 时期账，python 评测路径判定语义无变化）；家族内泄漏是设计语义（validators 四胞胎共享坑位）；单模型 n=10，方向性证据。产物：`evals/ablation-results-v2.json`。

## 🐛 修复历程（真实 bug 被评测揪出）

| 缺陷 | 发现方式 | 影响 |
|---|---|---|
| worktree .git 死链 | dry-run 实战 | tblib 部署崩 |
| 空轮 snapshot 崩溃 | validators 复测 | "只读不写"是合法状态 |
| 夹具出厂即修复版 | minidate 模型躺平 | F2P 防恒真违反 |
| pycache 差分噪声 | 休眠 314-pyc "消失" | 空提交崩溃 |
| from_store 不滤相位 | 组装根首跑 | 断点续跑从假状态继续 |
| 世界边界静默忽略 | T5.3 复测 | 假阴性（ADR-023 修复） |

**每一项都有 commit 可查。分件全绿不等于系统正确——整装运行 + 真实数据流才会暴露集成层缺陷。**

## 📁 项目结构

```
src/litmus/
├── agent.py            # 上游引擎主循环（四道门 · 并行调度）
├── llm.py              # LLM 通信（流式 · 重试 · 方言适配）
├── context.py          # 三层压缩（50/70/90）
├── governed_runner.py  # 组装根：治理层端到端总装
├── statemachine.py     # 显式六态状态机（转移表封闭）
├── events.py           # JSONL 事件账本（先落盘后前进）
├── verifier.py         # 三态判定器（七规则短路）
├── anticheat.py        # 四关防作弊本体
├── recovery.py         # 崩溃一致性（两段式 · 对账器 · 任务锁）
├── transactions.py     # 事务级回滚（worktree + 树哈希）
├── regression.py       # 回归任务定义与双清单采集
├── business.py         # 业务模式（分级治理入口：-p 接管 + /task，ADR-036）
├── strategy.py         # 策略制品与双闸门
├── verifstack.py       # 验证栈配方表（语言适配层：python/java）
├── invariants.py       # 可执行不变量注册表（§7.4 账本级核验，ADR-037）
└── ...                 # 共 52 文件（含 tools/web.py、tools/gh.py、tools/gitignore.py、guards.py、mcp_server.py）
```

<details>
<summary>全部 51 模块</summary>

| 模块 | 职责 |
|---|---|
| `agent.py` | 主循环（四道门 · 并行调度） |
| `anticheat.py` | 四关防作弊本体 |
| `bm25search.py` | BM25 错误定位检索（数据触发） |
| `business.py` | 业务模式（分级治理入口：`-p` 接管 + `/task`，ADR-036） |
| `checkpoints.py` | 会话级撤销（/undo） |
| `cli.py` | 交互式 REPL |
| `config.py` | 配置（.env + 环境变量） |
| `context.py` | 三层上下文压缩 |
| `ctxgov.py` | pytest 解析 + 大结果落盘 |
| `demo.py` | 离线剧本化演示 |
| `events.py` | JSONL 事件账本 |
| `freshness.py` | 写入即失效 + usage 锚定估算 |
| `guards.py` | 凭证路径守卫 / URL 出口检测 / 落账脱敏（ADR-030 三层） |
| `governed_runner.py` | **组装根**（治理层端到端总装） |
| `hooks.py` | 用户脚本钩子 |
| `llm.py` | LLM 通信层 |
| `mcp.py` | MCP 客户端 |
| `invariants.py` | 可执行不变量注册表（§7.4 账本级核验，ADR-037） |
| `memory.py` | 凭证制记忆存储 |
| `permissions.py` | 工具授权 |
| `projectrules.py` | 项目规则自动加载（AGENTS.md，ADR-041） |
| `prompt.py` | 系统提示 |
| `recovery.py` | 崩溃一致性四件套 |
| `regression.py` | 回归任务定义与双清单 |
| `repomap.py` | 仓库骨架（tree-sitter） |
| `sandbox.py` | VM 执行面 |
| `session.py` | 会话持久化 |
| `shell.py` | Shell 路由 |
| `snapshot.py` | 守卫版压缩 + 事实快照 |
| `statemachine.py` | 显式六态状态机 |
| `skills.py` | Skill 两级发现与按需加载（ADR-040） |
| `strategy.py` | 策略制品与双闸门 |
| `styleprofile.py` | 风格档案（暗发布） |
| `taskrunner.py` | 任务执行器 |
| `transactions.py` | 事务级回滚 |
| `verifstack.py` | 验证栈配方表（语言适配层：python/java，ADR-035） |
| `verifier.py` | 三态判定器 |
| `tools/` | 工具集（bash/edit/read/write/grep/glob/todo/agent/web_fetch/web_search/gh_issue/gh_ci/gh_pr_create/load_skill/mtimetrack） |
</details>

## 📄 License

MIT（继承上游 [CoreCoder](https://github.com/he-yufeng/CoreCoder)）。
