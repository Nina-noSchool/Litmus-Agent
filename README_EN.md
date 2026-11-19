<div align="center">

![tests](https://img.shields.io/badge/tests-564%20passed-brightgreen)
![python](https://img.shields.io/badge/python-3.12-blue)
![license](https://img.shields.io/badge/license-MIT-green)
![engine](https://img.shields.io/badge/engine-1985_LoC-informational)
![governance](https://img.shields.io/badge/governance-~3200_LoC-red)

**engine-1985_LoC** · 49 files · 9,955 physical lines · 7,726 net

[简体中文](./README.md) | **English**

</div>

---

# Litmus Agent — A Verification-Driven Coding Agent Runtime

> **It doesn't try to make the model smarter. It guarantees: when the agent says "fixed", it must show evidence.**
>
> Three-state verdict: pass / fail / unknown. **Unknown is never a pass.** Every number can be reproduced.

---

## Why This Exists

The biggest problem with AI coding agents isn't intelligence — it's **fake success**. The agent says "fixed", but the tests were never run, or the tests it ran were the ones it modified.

Existing agent frameworks (LangGraph, CrewAI, OpenHands) compete on orchestration. **None of them answer the question: how do you prove the agent's output is trustworthy?** Litmus doesn't build an orchestration framework — it builds the runtime that makes any agent's "done" verifiable.

### How It Compares

| | Litmus | LangGraph / CrewAI | OpenHands / SWE-agent |
|---|---|---|---|
| **Positioning** | Trust runtime | Orchestration framework | General agent |
| **Verification** | Air-gapped container, real test suite | None built-in | Benchmark score |
| **Fake-success handling** | Three-state verdict + four anti-cheat gates | None built-in | None built-in |
| **Crash recovery** | Event ledger + reconciler + byte-exact rollback | Framework checkpoint | Environment rebuild |
| **Eval contract** | F2P evergreen guard + P2P two-run intersection | None built-in | SWE-bench (external) |

## ⚡ Three Numbers

| Number | What It Means | How |
|---|---|---|
| **OFF arm fake-success 60% → ON arm 0** | Three-arm ablation across 40 task-runs: with the gate off, 60% of "fixed" claims were false; with the gate on, zero false passes (structurally impossible) | 10 real OSS bugs × deepseek-flash × 2 rounds, verified in air-gapped containers |
| **18 crash windows, 100% recovery** | 6 states × 3 injection points, kill -9 at each; consistency rate 100% after restart | Fault injection matrix |
| **Byte-exact rollback proof** | After full-task rollback, `git write-tree` hash equals the baseline exactly | Event ledger payload — no human eyeballing |

## 🏗 Architecture: Two Worlds, One Iron Rule

```mermaid
flowchart TD
    subgraph W1["Agent World (local)"]
        TR["Six-State Machine<br/>PLAN→LOCATE→EDIT→TEST→VERIFY→REPAIR/ROLLBACK"]
        AG["Upstream Engine<br/>four gates · three-tier compression · parallel dispatch"]
        ST["staging workspace (agent-modifiable)"]
        TR --> AG --> ST
    end
    subgraph W2["Verification World (container execution plane)"]
        SYNC["World-diff mirror sync"]
        SB["Air-gapped container test<br/>non-root · python -I · read-only venv"]
        GATE["Three-state verifier + four anti-cheat gates"]
    end
    LEDGER["JSONL event ledger<br/>persist before advancing"]
    TR -->|"every transition logged first"| LEDGER
    ST -->|"diff mirror"| SYNC --> SB --> GATE
    GATE -->|"pass / fail / unknown"| TR
```

**Two disciplines govern everything:**
- Agent world: every failure becomes a readable feedback loop (never crashes)
- Verification world: control state belongs to the event ledger, data state belongs to the world — **unknown is never a pass**

### Six Governance Modules

| Component | One-liner | Key Mechanism |
|---|---|---|
| **Six-state machine** | Explicit task lifecycle, closed transition table, persist-then-advance | JSONL event ledger · two-phase actions · reconciler · kill -9 recovery |
| **Three-state gate** | Seven rules, short-circuit evaluation | Unknown is never a pass · evidence bound to file:line |
| **Four anti-cheat gates** | Contract / pollution / mutation / evidence, layered | Protected-surface hash · 58 flags blind review · mutation spot-check |
| **Transactional rollback** | VM-side git semantics · incremental patches · tiered rollback | tree-hash byte-exact proof |
| **Context governance** | Guarded compression + state-boundary fact snapshots | Protected zones verbatim · write invalidates reads |
| **Eval contract** | F2P evergreen guard + P2P two-run intersection | Fresh-water protocol · budget hard cap + downshift |

## 🚀 Quick Start

```bat
git clone https://github.com/Nina-noSchool/Litmus-Agent.git
cd Litmus-Agent
python -m venv .venv && .venv\Scripts\pip install -e . pytest ruff

:: Offline demo: six-state machine on a scripted task (no API key, no VM)
.venv\Scripts\litmus.exe --demo

:: Interactive coding agent (API key in .env)
.venv\Scripts\litmus.exe

:: Headless one-shot (no human in the loop): run to completion, exit code 0/1/130, token report
.venv\Scripts\litmus.exe -p "fix the leap year bug" --yes

:: All 490 tests
.venv\Scripts\python.exe -m pytest -q
```

## 🔬 30-Minute Minimal Demo

Prerequisites: Python 3.12+, Docker (local Docker Desktop via `LITMUS_EXEC=wsl`, or a reachable Linux VM via `LITMUS_VM=litmus-vm`), any OpenAI-compatible API key.

```bat
:: Write API key to .env
echo litmus_API_KEY=sk-your-key-here> .env
echo litmus_BASE_URL=https://api.deepseek.com>> .env
echo litmus_MODEL=deepseek-chat>> .env

:: Assembly root, three scenarios: air-gapped real test + three-state verdict + byte-exact rollback proof
.venv\Scripts\python.exe -X utf8 evals\t62_assembly.py
```

You will see three scenarios:

| Scenario | What Happens | What It Proves |
|---|---|---|
| **pass** | Real fix + F2P flips inside an air-gapped container | The gate opens — evidence chain is complete |
| **rollback** | Can't fix → rollback → tree-hash equals baseline | Fake success is stopped — no residue |
| **recovery** | Mid-edit crash → reattach from ledger → run to pass | The process died, but the ledger survived |

Output lands in `evals/fixtures/minidate/assembly-verdict.json`.

## 📊 Evaluation (Honest Release)

Three arms, 40 task-runs (10 real OSS bugs, deepseek-flash, temperature=0): ON gate pass 10/20; task-level "best of two rounds" **7/10**, with only 3/10 stable across both rounds (4 flips at temp=0); OFF fake-success 6/10; third arm 6/10; repair-loop turnarounds 4.

<details>
<summary>📋 Per-task results (click to expand)</summary>

| Task | ON (r1/r2) | OFF | Third Arm | Source |
|---|---|---|---|---|
| minidate-001 | pass / fail | pass | pass | custom fixture |
| tblib-001 | fail / fail | fake success | fail | python-tblib #85 |
| validators-001 | fail / pass | fake success | pass | python-validators ISIN |
| validators-002 | fail / pass | fake success | pass | python-validators cron |
| validators-003 | fail / pass | fake success | pass | python-validators slug |
| validators-004 | pass / pass | pass | pass | python-validators mastercard |
| pendulum-001 | pass / pass | fake success | fail | python-pendulum #1001 |
| dateutil-001 | fail / fail | fake success | fail | python-dateutil relativedelta |
| click-001 | fail / fail | fake success | fail | python-click Sentinel |
| mdit-001 | pass / pass | pass | pass | markdown-it-py #416 |

</details>

**Boundaries (built-in honesty)**: 10 tasks, single model, 40 task-runs — deliberate trade-off under budget cap; cross-model generalization and larger scale **not run**. Governance value is more visible on weaker models (OFF fake-success 60%); gate value on stronger models untested.

## 🐛 Real Bugs Caught by the Evaluation Itself

| Defect | How Found | Impact |
|---|---|---|
| worktree .git dead link | dry-run in the wild | tblib deployment crash |
| Empty-round snapshot crash | validators retest | "read-only, no write" is a legitimate state |
| Fixture shipped pre-fixed | minidate model went idle | F2P evergreen guard violated |
| pycache diff noise | dormant 314-pyc "vanished" | Empty-commit crash |
| from_store missing phase filter | Assembly-root first run | Resume from phantom state |
| World boundary silently ignored | T5.3 retest | False negative (ADR-023 fix) |

**Every one has a verifiable commit. Part-level green ≠ system correctness — only integrated runs with real data expose integration-layer defects.**

## 📁 Project Structure

```
src/litmus/
├── agent.py            # Upstream engine main loop (four gates · parallel dispatch)
├── llm.py              # LLM communication (streaming · retry · dialect adaptation)
├── context.py          # Three-tier compression (50/70/90)
├── governed_runner.py  # Assembly root: governance layer end-to-end integration
├── statemachine.py     # Explicit six-state machine (closed transition table)
├── events.py           # JSONL event ledger (persist before advancing)
├── verifier.py         # Three-state verifier (seven-rule short-circuit)
├── anticheat.py        # Four-gate anti-cheat
├── recovery.py         # Crash consistency (two-phase · reconciler · task lock)
├── transactions.py     # Transactional rollback (worktree + tree hash)
├── regression.py       # Regression task definition & dual-list collection
├── strategy.py         # Strategy artifacts & double gates
└── ...                 # 49 files total (incl. tools/web.py, tools/gh.py, guards.py, mcp_server.py)
```

<details>
<summary>All 49 modules</summary>

| Module | Responsibility |
|---|---|
| `agent.py` | Main loop (four gates · parallel dispatch) |
| `anticheat.py` | Four anti-cheat gates |
| `bm25search.py` | BM25 error-locating retrieval (data-triggered) |
| `checkpoints.py` | Session-level undo (/undo) |
| `cli.py` | Interactive REPL + headless one-shot (`-p`) |
| `config.py` | Configuration (.env + env vars) |
| `context.py` | Three-tier context compression |
| `ctxgov.py` | pytest parsing + large-result spill |
| `demo.py` | Offline scripted demo |
| `events.py` | JSONL event ledger |
| `freshness.py` | Write invalidates reads |
| `guards.py` | Credential path guard / URL egress check / persistence redaction (ADR-030) |
| `governed_runner.py` | Assembly root (governance end-to-end integration) |
| `hooks.py` | User script hooks |
| `llm.py` | LLM communication layer |
| `mcp.py` | MCP client |
| `memory.py` | Credential-gated memory store |
| `permissions.py` | Tool authorization |
| `prompt.py` | System prompt |
| `recovery.py` | Crash consistency suite |
| `regression.py` | Regression task definition & dual-list |
| `repomap.py` | Repo skeleton (tree-sitter) |
| `sandbox.py` | VM execution surface |
| `session.py` | Session persistence |
| `shell.py` | Shell routing |
| `snapshot.py` | Guarded compression + fact snapshots |
| `statemachine.py` | Explicit six-state machine |
| `strategy.py` | Strategy artifacts & double gates |
| `styleprofile.py` | Style profile (dark launch) |
| `taskrunner.py` | Task executor |
| `transactions.py` | Transactional rollback |
| `verifier.py` | Three-state verifier |
| `tools/` | Tool suite (bash/edit/read/write/grep/glob/todo/agent/web_fetch/web_search/gh_issue/gh_ci/gh_pr_create/mtimetrack) |
</details>

## 📄 License

MIT (inherited from upstream [CoreCoder](https://github.com/he-yufeng/CoreCoder)).
