"""验证栈配方表（ADR-035）——语言是数据，不是代码分支。

治理层（状态机/事件账/两段式/回滚树哈希/记忆/预算）操作的是文件 + git +
事件流，不认识"代码语言"；绑语言的只有验证世界的常量。本模块把两门语言
的差异压缩成一张配方表（ADR-013：无 Protocol、无注册——两个具体配方 +
一个探测函数，派发在唯一收口 governed_runner._hardened_run）：

- **python**：镜像 = python:3.12-slim + 专用 venv(pytest)；运行 = pytest -I；
  解析 = pytest -v 文本（ctxgov.parse_pytest_report）。常量本体在 sandbox
  （历史在先，零迁移风险——本模块只声明 java 侧新常量）。
- **java**：镜像 = maven:3.9-eclipse-temurin-17 + 构建期 go-offline 预装依赖
  （比 pip freeze 更显式的依赖预装插件）；运行 = mvn -o clean test——Maven
  **原生离线模式**（-Dmaven.repo.local=/opt/m2 只读仓库）比 Python 侧的
  "--network none 断网断言"更硬：网络旗与依赖解析禁网双保险，用户代码
  "偷换依赖"的攻击面更小；解析 = surefire XML（结构化、确定性——比
  pytest -v 文本刮取更可靠，ctxgov.parse_surefire_reports）。

语言来源：TaskInstance.language（评测任务声明）；detect_language 服务于
业务模式（用户拿自己的仓库来用，不写任务 JSON）。unknown 显式报错而非
静默错配——语言猜错 = 验证世界跑错配方，宁可拒收。

v1 范围（诚实边界）：单模块 Maven + 标准布局 + JUnit5；Gradle/多模块/
私服依赖在 backlog。模型可见字符串英文（ADR-016）。

PYTHON_BIZ_DOCKERFILE 是业务模式的烤层配方（ADR-036）。
"""

from __future__ import annotations

from pathlib import Path

__all__ = [
    "JAVA_BASE_DOCKERFILE",
    "JAVA_REPO_DOCKERFILE",
    "LANGUAGES",
    "LOCK_NAMES",
    "PYTHON_BIZ_DOCKERFILE",
    "detect_language",
    "java_base_image",
]

# 封闭语言集（TaskInstance.language 与 validate_task 的合法域）
LANGUAGES = frozenset({"python", "java"})

# ---- java 配方常量（消费方：sandbox 镜像/模板函数）----

JAVA_BASE_IMAGE = "litmus-java-base"

# 基础镜像：maven 官方镜像自带 JDK+Maven 二进制——Litmus 从头到尾不碰 javac；
# git 装进镜像（事务层 VM 侧 git 语义在容器里的等价物）；非 root agent 与
# python 配方同构。uid 1000 必须归 agent：temurin 镜像（Ubuntu 24.04）出厂
# 自带 uid-1000 的 ubuntu 用户——撞号会让 useradd 直接失败，先删再建；
# 且 wsl 侧工作区文件属主是 uid 1000，容器内 agent 必须同 uid 才能写 target/
JAVA_BASE_DOCKERFILE = (
    "FROM maven:3.9-eclipse-temurin-17\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends git "
    "&& rm -rf /var/lib/apt/lists/*\n"
    "RUN userdel -r ubuntu 2>/dev/null; useradd -m -u 1000 agent\n"
)

# per-repo 层：pom.xml 坐标即锁（构建期联网预装依赖 + 插件到 /opt/m2，
# root 所有、agent 只读）。烤层两步：go-offline/resolve-plugins 预取 +
# **基线真跑一次 mvn test**（-Dmaven.test.failure.ignore=true——基线 F2P 本
# 就应失败，退出码 0）：把 surefire 运行时 provider（go-offline 的已知盲区，
# t63 冒烟实测命中：surefire-junit-platform 不在 go-offline 闭包内）随基线
# 一次性烤全，运行期 mvn -o 才是真离线。附带红利：基线编译不过 = 烤层失败
# ——夹具自检前移到镜像构建。
JAVA_REPO_DOCKERFILE = (
    "FROM __BASE__\n"
    "COPY pom.xml /opt/repo/pom.xml\n"
    "COPY src /opt/repo/src\n"
    "RUN cd /opt/repo && mvn -q -B -Dmaven.repo.local=/opt/m2 "
    "dependency:go-offline dependency:resolve-plugins\n"
    "RUN cd /opt/repo && mvn -q -B -Dmaven.repo.local=/opt/m2 "
    "test -Dmaven.test.failure.ignore=true\n"
)

# 锁文件名：python = requirements.lock；java = pom.xml（坐标即锁——
# 依赖漂移的防线从"freeze 对账"换成"mvn -o 离线解析拒新依赖"）
LOCK_NAMES = {"python": "requirements.lock", "java": "pom.xml"}

# 业务模式 python 烤层（ADR-036）：requirements.txt / requirements.lock 皆
# 认（__LOCK__ 由调用方按实际锁名替换）。pyproject-only 仓的完整烤层属 v2
# （pip install -e . 需要 src 就位）；两者皆无 = base-only 裸跑（pytest 已
# 烤），降级如实标注
PYTHON_BIZ_DOCKERFILE = (
    "FROM __BASE__\n"
    "COPY __LOCK__ /opt/repo-__LOCK__\n"
    "RUN /opt/venv/bin/pip install --no-cache-dir -r /opt/repo-__LOCK__\n"
)


# java_base_image: per-repo java 镜像引用（build_java_repo_image 的产物名）
def java_base_image() -> str:
    return JAVA_BASE_IMAGE


# detect_language: 仓库自描述物 → 语言（业务模式用；评测任务走声明字段）
def detect_language(repo_dir: Path) -> str:
    """pom/gradle → java；pyproject/setup → python；都没有 → unknown。

    unknown 不是错误返回值——调用方必须显式处置（拒收或要求声明），
    静默猜一个语言 = 验证世界跑错配方。
    """
    repo_dir = Path(repo_dir)
    if (repo_dir / "pom.xml").is_file() or (repo_dir / "build.gradle").is_file() or (repo_dir / "build.gradle.kts").is_file():
        return "java"
    if (repo_dir / "pyproject.toml").is_file() or (repo_dir / "setup.py").is_file() or (repo_dir / "setup.cfg").is_file():
        return "python"
    return "unknown"
