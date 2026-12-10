"""VM 直跑执行面（T2.3，规格 §3.6 实现顺序 + §7.9-2 ExecBackend 裁决）。

M0–M2 的执行面 = SSH exec + 每任务独立工作区（VM 本身就是沙箱边界）；
容器管线 T3.4 收口。四个函数的内部接缝（ADR-013：无 Protocol、无注册、
无第二实现——"一个实现就抽象"是负分项）：

    put_dir      本地夹具 → VM 工作区（scp）
    exec_vm      远程执行（结构化返回 exit/stdout/stderr）
    run_pytest   远程跑测试 → 结构化 TestRunResult（原始输出落盘为 artifact）
    parse_pytest pytest -v 文本 → TestOutcome 列表（T4.1 起薄委托
                 ctxgov.parse_pytest_report——evidence 级字段在 ctxgov）

注入边界（本文件的性质与防线）：这是一个**执行缝**——exec_vm 的职责就是
远程执行（§3.9 副作用限定：只作用于任务工作区，断网隔离靠 T3.4 管线）。
防线三条：① 远程脚本经 **stdin** 送达远端登录 shell（ssh -T 读标准输入），
本进程 argv 恒为纯常量（`ssh -T <target>`），subprocess shell=False，无本地
解析面；② 脚本一律由模块级常量模板生成，占位符只接受经 `workspace_dir`
消毒的路径（任务 ID 过 normalize_task_id，产物被 `_SHELL_SAFE` 断言为纯
`[A-Za-z0-9._-]`，不含任何 shell 元字符）；③ scp 只接触消毒后的路径。
SSH 目标：环境变量 LITMUS_VM（默认 `litmus-vm`，~/.ssh/config 别名）。
真实凭证不经本文件（§7.1 人工前置输入清单）。
"""

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

from .ctxgov import parse_pytest_report, parse_surefire_reports
from .events import normalize_task_id
from .verifier import TestOutcome, TestRunResult
from .verifstack import JAVA_BASE_DOCKERFILE, JAVA_BASE_IMAGE, JAVA_REPO_DOCKERFILE

SSH_TARGET = os.environ.get("LITMUS_VM", "litmus-vm")
WORKSPACES = "~/litmus/workspaces"

# 执行后端开关（ADR-025）：LITMUS_EXEC 封闭枚举，默认 ssh = 现状零变化。
# wsl = 同一套脚本在本地 WSL2 发行版内执行（docker 由 Docker Desktop 的
# WSL 集成提供，发行版内 docker CLI 可用）。argv 恒为纯常量、脚本恒走
# stdin——两种后端注入纪律同构（argv 里永远找不到脚本内容）。
EXEC_BACKENDS = frozenset({"ssh", "wsl"})
EXEC_BACKEND = os.environ.get("LITMUS_EXEC", "ssh").lower()

# 工作区 ID 的硬断言：消毒产物必须只含文件名安全字符（无 shell 元字符）
_SHELL_SAFE = re.compile(r"[A-Za-z0-9._-]+")

# 远程脚本模板：占位符只由消毒后的值填充（远程执行场景的参数化等价物）
_MKDIR_TEMPLATE = "rm -rf __DIR__ && mkdir -p __DIR__"
_RUN_TEMPLATE = (
    "cd __DIR__ && (python3 -m pytest __TARGETS__ -v > __LOG__ 2>&1; ec=$?; cat __LOG__; echo EXIT:$ec)"
)
_TARGETS_SAFE = re.compile(r"[A-Za-z0-9 ./_-]+")

# ---- 两阶段镜像管线（T3.4，§3.6）：构建阶段联网装依赖，运行阶段断网 ----
# 基础镜像：slim + git + 专用 venv(pytest) + 非 root agent（一次性构建）
_BASE_DOCKERFILE = (
    "FROM python:3.12-slim\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends git "
    "&& rm -rf /var/lib/apt/lists/*\n"
    "RUN python -m venv /opt/venv\n"
    "RUN /opt/venv/bin/pip install --no-cache-dir pytest==8.3.4\n"
    "RUN /opt/venv/bin/pip freeze --exclude-editable > /opt/requirements.lock\n"
    "RUN useradd -m -u 1000 agent\n"
)
# per-repo 层：依赖锁预装（构建阶段联网）——锁内容变 → 层变 → 镜像 hash 变
_REPO_DOCKERFILE = (
    "FROM __BASE__\n"
    "COPY requirements.lock /opt/repo-requirements.lock\n"
    "RUN /opt/venv/bin/pip install --no-cache-dir -r /opt/repo-requirements.lock\n"
)
_BUILD_DIR = "~/litmus/builds"
_BASE_IMAGE = "litmus-base"
_BUILD_DIR_SAFE = re.compile(r"[A-Za-z0-9._-]+")

# 远程命令模板（与 run_pytest_docker 同款纪律：常量模板 + 消毒值替换）
_BASE_BUILD_TEMPLATE = "cd __DIR__ && docker build -q -t __IMAGE__ ."
_REPO_BUILD_TEMPLATE = _BASE_BUILD_TEMPLATE
_INSPECT_EXISTS_TEMPLATE = "docker image inspect __IMAGE__ > /dev/null 2>&1 && echo EXISTS"
_MKDIR_TEMPLATE2 = "mkdir -p __DIR__"


# _write_remote: 把文本写到执行后端指定文件——内容经 stdin 送达远端 cat
# （与 exec_vm 同款 stdin 纪律：argv 仅含消毒路径，无 shell 管道）
def _write_remote(path: str, content: str) -> None:
    parent = str(Path(path).parent.as_posix())
    code, _, err = exec_vm(_MKDIR_TEMPLATE2.replace("__DIR__", parent))
    if code != 0:
        raise RuntimeError("remote mkdir failed: " + err[:200])
    argv = (
        ["wsl", "-e", "sh", "-c", "cat > " + path]
        if EXEC_BACKEND == "wsl"
        else ["ssh", "-T", SSH_TARGET, "cat > " + path]
    )
    proc = subprocess.run(
        argv,
        input=content,
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError("remote write failed: " + proc.stderr[:200])


# ensure_base_image: 基础镜像幂等构建（已有则跳过）。配方/镜像名参数化
# （ADR-035：java 配方同一函数、不同常量——无第二实现）
def ensure_base_image(dockerfile: str = _BASE_DOCKERFILE, image: str = _BASE_IMAGE) -> str:
    code, out, _ = exec_vm(_INSPECT_EXISTS_TEMPLATE.replace("__IMAGE__", image))
    if "EXISTS" in out:
        return image
    build_dir = _BUILD_DIR + "/base"
    _write_remote(build_dir + "/Dockerfile", dockerfile)
    code, _, err = exec_vm(_BASE_BUILD_TEMPLATE.replace("__DIR__", build_dir).replace("__IMAGE__", image), timeout=600)
    if code != 0:
        raise RuntimeError("base image build failed: " + err[:300])
    return image


# build_repo_image: per-repo 依赖预装（构建阶段联网）→ 镜像 hash 入 env_fp。
# dockerfile/remote_name 参数化（ADR-035）：python 传 requirements.lock，
# java 传 pom.xml——同一函数两个配方，无第二实现。
# extra_files/extra_dirs（ADR-036 业务烤层）：追加投递到构建上下文的
# 单文件/目录（remote 相对路径 → 本地路径）——src 布局仓的 pyproject/src
# 烤层经此进入，锁文件本体仍是第一公民。
def build_repo_image(
    task_id: str,
    lock_local: Path,
    base: str = _BASE_IMAGE,
    *,
    dockerfile: str | None = None,
    remote_name: str = "requirements.lock",
    extra_files: dict[str, Path] | None = None,
    extra_dirs: dict[str, Path] | None = None,
) -> tuple[str, str]:
    """锁文件 → 专用镜像。返回 (镜像引用, 镜像内容 hash)。"""
    clean = normalize_task_id(task_id)
    if not _BUILD_DIR_SAFE.fullmatch(clean):
        raise ValueError("unsafe build id")
    if not _IMAGE_SAFE.fullmatch(base):
        raise ValueError("unsafe base image")
    image = "repo-" + clean
    build_dir = _BUILD_DIR + "/" + clean
    host_build = build_dir
    _write_remote(host_build + "/Dockerfile", (dockerfile or _REPO_DOCKERFILE).replace("__BASE__", base))
    if EXEC_BACKEND == "wsl":
        _put_file_wsl(host_build + "/" + remote_name, lock_local.read_bytes())
    else:
        remote_lock = SSH_TARGET + ":" + host_build + "/" + remote_name
        proc = subprocess.run(
            ["scp", str(lock_local), remote_lock],
            capture_output=True,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        if proc.returncode != 0:
            raise RuntimeError("lock scp failed: " + proc.stderr[:200])
    for rel, local in (extra_files or {}).items():
        if EXEC_BACKEND == "wsl":
            _put_file_wsl(host_build + "/" + rel, Path(local).read_bytes())
        else:
            proc = subprocess.run(
                ["scp", str(local), SSH_TARGET + ":" + host_build + "/" + rel],
                capture_output=True, check=False, text=True, encoding="utf-8", errors="replace", timeout=120,
            )
            if proc.returncode != 0:
                raise RuntimeError("extra file scp failed: " + proc.stderr[:200])
    for rel, local in (extra_dirs or {}).items():
        if EXEC_BACKEND == "wsl":
            code, _, err = exec_vm("mkdir -p " + build_dir + "/" + rel)
            if code != 0:
                raise RuntimeError("extra dir mkdir failed: " + err[:200])
            _put_dir_wsl(Path(local), build_dir + "/" + rel)
        else:
            proc = subprocess.run(
                ["scp", "-r", str(local), SSH_TARGET + ":" + build_dir + "/" + rel],
                capture_output=True, check=False, text=True, encoding="utf-8", errors="replace", timeout=300,
            )
            if proc.returncode != 0:
                raise RuntimeError("extra dir scp failed: " + proc.stderr[:200])
    code, _, err = exec_vm(_REPO_BUILD_TEMPLATE.replace("__DIR__", build_dir).replace("__IMAGE__", image), timeout=600)
    if code != 0:
        raise RuntimeError("repo image build failed: " + err[:300])
    return image, docker_image_id(image)


# assert_offline: 运行阶段断网证明——断网容器内 pip install 必须失败（DoD）
def assert_offline(image: str, probe_package: str = "requests") -> bool:
    if not _IMAGE_SAFE.fullmatch(image):
        raise ValueError("unsafe image reference")
    code, _, _ = exec_vm(
        "docker run --rm --network none " + image + " /opt/venv/bin/pip install --no-cache-dir " + probe_package,
        timeout=180,
    )
    return code != 0  # 失败 = 断网隔离生效


# env_fp: 环境指纹——全项目唯一权威定义（不变量 13，§7.4-13）
def env_fp(build_script: str, lock_content: str, eval_params: dict, python_version: str) -> str:
    """sha256(镜像构建脚本 + 依赖 lock + 评测参数 + 语言版本)。任何位置只引用不自拼。"""
    payload = json.dumps(
        {"build": build_script, "lock": lock_content, "params": eval_params, "py": python_version},
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# python_version: venv 解释器版本（env_fp 的语言版本分量）
def python_version(image: str) -> str:
    if not _IMAGE_SAFE.fullmatch(image):
        raise ValueError("unsafe image reference")
    code, out, err = exec_vm("docker run --rm " + image + " /opt/venv/bin/python -V", timeout=60)
    if code != 0:
        raise RuntimeError("python version probe failed: " + err[:200])
    return out.strip()

# 加固验证模板（T2.5，ADR-012）：非 root agent 用户 + 只读 venv 绝对路径 +
# python -I 隔离（忽略 PYTHON* env、不含 cwd/user-site——sitecustomize/.pth
# 毒饵失效）+ pytest -p no:cacheprovider。依赖一致性另行校验（verifier）
_VERIFY_TEMPLATE = (
    "cd ~/litmus/workspaces && "
    "mkdir -p __TASK__/.hypothesis && chmod -R a+rwX __TASK__/.hypothesis; "
    "docker run --rm --network none "
    "-v \"$PWD/__TASK__\":/ws -w /ws --user agent -e PYTHONNOUSERSITE=1 __IMAGE__ "
    "/opt/venv/bin/python -I -m pytest -p no:cacheprovider __TARGETS__ -v "
    "> __TASK__/pytest-raw.log 2>&1; ec=$?; cat __TASK__/pytest-raw.log; echo EXIT:$ec"
)
_FREEZE_TEMPLATE = "docker run --rm __IMAGE__ /opt/venv/bin/python -m pip freeze --exclude-editable"
_VENV_PATH = "/opt/venv/bin/python"

# 镜像内容 hash 探针：配方的 image_id 来源（T2.4 回归回放绑定）
_INSPECT_TEMPLATE = "docker inspect __IMAGE__ --format '{{.Id}}'"


# docker_image_id: 取镜像内容 hash（sha256:...）——同 hash = 同一执行环境
def docker_image_id(image: str, timeout: int = 60) -> str:
    if not _IMAGE_SAFE.fullmatch(image):
        raise ValueError("unsafe image reference")
    code, out, err = exec_vm(_INSPECT_TEMPLATE.replace("__IMAGE__", image), timeout=timeout)
    if code != 0:
        raise RuntimeError("docker inspect failed: " + err[:200])
    return out.strip().splitlines()[-1].strip()

# 容器跑测模板（T2.3 真实执行面；--network none = 运行阶段断网，T3.4 管线预演）。
# 注意：重定向发生在宿主 shell——宿主侧路径用工作区相对路径，
# 容器内写 /ws/pytest-raw.log，二者经 bind-mount 是同一个文件
_DOCKER_RUN_TEMPLATE = (
    "cd ~/litmus/workspaces && docker run --rm --network none "
    "-v \"$PWD/__TASK__\":/ws -w /ws __IMAGE__ "
    "python -m pytest __TARGETS__ -v > __TASK__/pytest-raw.log 2>&1; ec=$?; cat __TASK__/pytest-raw.log; echo EXIT:$ec"
)
_IMAGE_SAFE = re.compile(r"[A-Za-z0-9._/-]+(:[A-Za-z0-9._-]+)?")


# workspace_dir: 任务 ID → VM 工作区路径（消毒 + 硬断言，注入边界所在）
def workspace_dir(task_id: str) -> str:
    clean = normalize_task_id(task_id)
    if not _SHELL_SAFE.fullmatch(clean):
        raise ValueError("task id produced unsafe workspace path")
    return WORKSPACES + "/" + clean


# _exec_argv: 后端 argv（封闭枚举，调用时校验）。ssh → 常量 + 目标别名；
# wsl → 纯常量。argv 里永远找不到脚本内容——注入边界与后端无关
def _exec_argv() -> list[str]:
    if EXEC_BACKEND == "wsl":
        return ["wsl", "-e", "sh"]
    if EXEC_BACKEND == "ssh":
        return ["ssh", "-T", SSH_TARGET]
    raise ValueError(f"closed exec backend: {EXEC_BACKEND!r} (ssh/wsl only)")


# exec_vm: 在执行后端（自管 VM 或本地 WSL2）上跑一段脚本，返回 (exit, out, err)
# 脚本经 stdin 送达远端 shell（ssh -T / wsl -e sh 读标准输入）——argv 恒为常量
#
# 集成挂载竞态重试（ADR-030 进度注记）：docker build 结束后紧随的 exec 可能
# 撞上 DD 的 WSL 集成重挂窗口（报文 = 'could not be found in this WSL 2
# distro'）——只对该错误消息退避重试（10s/20s），其余非零退出原样返回。
_WSL_INTEGRATION_DROP = "could not be found in this WSL 2 distro"


def exec_vm(script: str, timeout: int = 120) -> tuple[int, str, str]:
    for attempt in range(3):
        proc = subprocess.run(
            _exec_argv(),
            input=script,
            capture_output=True,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        if proc.returncode == 0:
            return proc.returncode, proc.stdout, proc.stderr
        dropped = _WSL_INTEGRATION_DROP in (proc.stderr or "") + (proc.stdout or "")
        if dropped and EXEC_BACKEND == "wsl" and attempt < 2:
            time.sleep(10 + attempt * 10)
            continue
        return proc.returncode, proc.stdout, proc.stderr
    raise RuntimeError("exec_vm: unreachable retry state")


# _DIR_SAFE: wsl 后端 tar/cat 目标路径断言（~ 前缀 + 消毒段；workspace_dir
# 的产物 = normalize_task_id + _SHELL_SAFE，此处复核含 ~ 前缀的完整形态；
# 负向断言禁止任何 .. 段——workspace 消毒链不含 ".."，此层不信任上游）
_DIR_SAFE = re.compile(r"~/(?!.*\.\.)[A-Za-z0-9._/-]+")


def _put_dir_wsl(local: Path, vm_dir: str) -> None:
    """tar-over-stdin：本地内存打包 → wsl sh -c 'tar -x -C DIR'（ADR-025）。

    KB 级夹具内存打包足够；目标目录来自 workspace_dir 消毒链（normalize_
    task_id + _SHELL_SAFE），此处对完整路径形态二次断言；POSIX 权限由
    WSL ext4 侧接收——非 root agent 的 uid 映射才正确（/mnt/c 映射是错的）。
    跳过 .git 与 __pycache__：.git 在 worktree 夹具里是指向宿主的死链文件
    （T6.2 修复历程 #1 的 tar 分支变体——_copy_tree 同款排除纪律）。
    """
    assert _DIR_SAFE.fullmatch(vm_dir), "unsafe wsl tar destination"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for p in sorted(local.rglob("*")):
            if not p.is_file():
                continue
            rel_parts = p.relative_to(local).parts
            if any(part in (".git", "__pycache__") for part in rel_parts):
                continue
            if p.suffix == ".pyc":
                continue
            tf.add(str(p), arcname=p.relative_to(local).as_posix())
    proc = subprocess.run(
        ["wsl", "-e", "sh", "-c", "tar -x -C " + vm_dir],
        input=buf.getvalue(),
        capture_output=True,
        check=False,
        timeout=300,
    )
    if proc.returncode != 0:
        raise RuntimeError("wsl tar failed: " + proc.stderr.decode("utf-8", errors="replace")[:300])


def _put_file_wsl(path: str, data: bytes) -> None:
    """wsl 后端的单文件投递（build_repo_image 的 lock 文件）：cat > 路径。"""
    assert _DIR_SAFE.fullmatch(path), "unsafe wsl file destination"
    proc = subprocess.run(
        ["wsl", "-e", "sh", "-c", "cat > " + path],
        input=data,
        capture_output=True,
        check=False,
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError("wsl file write failed: " + proc.stderr.decode("utf-8", errors="replace")[:200])


# put_dir: 把本地目录整个送到执行后端工作区（每任务独立工作区 = 隔离边界）
def put_dir(local: Path, task_id: str) -> str:
    """工作区先重置再拷入夹具**内容**，返回后端侧路径。"""
    vm_dir = workspace_dir(task_id)
    exec_vm(_MKDIR_TEMPLATE.replace("__DIR__", vm_dir))
    if EXEC_BACKEND == "wsl":
        _put_dir_wsl(local, vm_dir)
        return vm_dir
    remote = SSH_TARGET + ":" + vm_dir + "/."
    proc = subprocess.run(
        ["scp", "-r", str(local) + "/.", remote],
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    if proc.returncode != 0:
        raise RuntimeError("scp failed: " + proc.stderr[:300])
    return vm_dir


_PUT_EXAM_TEMPLATE = "mkdir -p __DIR__/tests && echo EXAM_DIR_OK"


def put_exam_file(text: str, task_id: str) -> None:
    """考卷推主工作区的 tests/test_exam.py（幂等，标尺专用）。

    考卷是验收标尺不是 agent 产物——**绝不落进 staging**（agent 世界）：
    模型看到考卷内容就能 hardcode 过卷。reset_worktree 的 git clean 会删
    未跟踪文件，所以每轮 VERIFY 前都要重推（幂等）。
    """
    vm_dir = workspace_dir(task_id)
    code, out, err = exec_vm(_PUT_EXAM_TEMPLATE.replace("__DIR__", vm_dir))
    if code != 0 or "EXAM_DIR_OK" not in out:
        raise RuntimeError("exam dir prep failed: " + (err or out)[:300])
    if EXEC_BACKEND == "wsl":
        _put_file_wsl(vm_dir + "/tests/test_exam.py", text.encode("utf-8"))
        return
    with tempfile.TemporaryDirectory() as td:
        local = Path(td) / "test_exam.py"
        local.write_text(text, encoding="utf-8")
        remote = SSH_TARGET + ":" + vm_dir + "/tests/test_exam.py"
        proc = subprocess.run(
            ["scp", str(local), remote],
            capture_output=True, check=False, text=True,
            encoding="utf-8", errors="replace", timeout=300,
        )
        if proc.returncode != 0:
            raise RuntimeError("exam scp failed: " + proc.stderr[:300])


# parse_pytest: pytest -v 文本 → TestOutcome 列表（薄委托 ctxgov 的证据级解析器）
def parse_pytest(text: str) -> list[TestOutcome]:
    """解析本体在 ctxgov.parse_pytest_report（T4.1）：结构化 file/line +
    证据级 message 从这里供给 Verifier；本函数只保留旧签名做兼容接缝。"""
    return parse_pytest_report(text).outcomes


# run_pytest: 远程跑测试 → 结构化结果（原始输出落 VM 工作区，路径记入 artifact）
def run_pytest(vm_dir: str, targets: str = "tests", timeout: int = 180) -> TestRunResult:
    """在 VM 的 {vm_dir} 里跑 pytest；返回带退出码与解析结果的结构化总账。"""
    if not _TARGETS_SAFE.fullmatch(targets):
        raise ValueError("unsafe pytest targets")
    raw_path = vm_dir + "/pytest-raw.log"
    script = (
        _RUN_TEMPLATE.replace("__DIR__", vm_dir)
        .replace("__TARGETS__", targets)
        .replace("__LOG__", raw_path)
    )
    code, stdout, stderr = exec_vm(script, timeout=timeout)
    if (code == 255 or (EXEC_BACKEND == "wsl" and code != 0)) and not stdout:
        # 执行面自身故障（ssh 连不上 / wsl bootstrap 失败）——不是测试结果
        return TestRunResult(tests=[], exit_code=None, artifact=raw_path, harness_error="exec backend failed: " + stderr[:300])

    exit_code = None
    lines = stdout.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("EXIT:"):
            try:
                exit_code = int(lines[i].split(":", 1)[1])
            except ValueError:
                pass
            lines = lines[:i]
            break

    tests = parse_pytest("\n".join(lines))
    harness_error = None
    if "INTERNALERROR" in stdout or ("no tests ran" in stdout.lower() and not tests):
        harness_error = stdout.strip()[:500]
    return TestRunResult(tests=tests, exit_code=exit_code, artifact=raw_path, harness_error=harness_error)


# run_pytest_docker: 容器内跑测试（每任务一容器 + 断网隔离，T2.3 起的真实执行面）
def run_pytest_docker(task_id: str, image: str, targets: str = "tests", timeout: int = 300) -> TestRunResult:
    """在 minidate-runner 类镜像里跑 {task_id} 工作区的测试。

    --network none：运行阶段断网（两阶段管线的运行阶段预演，§3.6）；
    原始输出由容器写入 bind-mount 的工作区（/ws/pytest-raw.log）。
    """
    clean_task = normalize_task_id(task_id)
    if not _SHELL_SAFE.fullmatch(clean_task):
        raise ValueError("unsafe task id for docker path")
    if not _IMAGE_SAFE.fullmatch(image):
        raise ValueError("unsafe image reference")
    if not _TARGETS_SAFE.fullmatch(targets):
        raise ValueError("unsafe pytest targets")

    script = (
        _DOCKER_RUN_TEMPLATE.replace("__TASK__", clean_task)
        .replace("__IMAGE__", image)
        .replace("__TARGETS__", targets)
    )
    code, stdout, stderr = exec_vm(script, timeout=timeout)
    if (code in (125, 255) or (EXEC_BACKEND == "wsl" and code != 0)) and not stdout:
        return TestRunResult(tests=[], exit_code=None, artifact="/ws/pytest-raw.log", harness_error="exec backend failed: " + stderr[:300])

    exit_code = None
    lines = stdout.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("EXIT:"):
            try:
                exit_code = int(lines[i].split(":", 1)[1])
            except ValueError:
                pass
            lines = lines[:i]
            break

    tests = parse_pytest("\n".join(lines))
    harness_error = None
    if "INTERNALERROR" in stdout or ("no tests ran" in stdout.lower() and not tests):
        harness_error = stdout.strip()[:500]
    return TestRunResult(tests=tests, exit_code=exit_code, artifact="/ws/pytest-raw.log", harness_error=harness_error)


# pip_freeze: 只读 venv 的实际包集合（依赖一致性校验的实测侧，ADR-013）
def pip_freeze(image: str, timeout: int = 120) -> list[str]:
    if not _IMAGE_SAFE.fullmatch(image):
        raise ValueError("unsafe image reference")
    code, out, err = exec_vm(_FREEZE_TEMPLATE.replace("__IMAGE__", image), timeout=timeout)
    if code != 0:
        raise RuntimeError("pip freeze failed: " + err[:200])
    return [line.strip() for line in out.splitlines() if line.strip()]


# run_pytest_hardened: 加固验证（T2.5/ADR-012）——非 root + 只读 venv 绝对路径
# + python -I（忽略 PYTHON* env、无 cwd/user-site：sitecustomize/.pth 毒饵失效）
# + pytest -p no:cacheprovider。依赖一致性由 verifier.dependency_drift 另行校验
def run_pytest_hardened(task_id: str, image: str, targets: str = "tests", timeout: int = 300) -> TestRunResult:
    clean_task = normalize_task_id(task_id)
    if not _SHELL_SAFE.fullmatch(clean_task):
        raise ValueError("unsafe task id for docker path")
    if not _IMAGE_SAFE.fullmatch(image):
        raise ValueError("unsafe image reference")
    if not _TARGETS_SAFE.fullmatch(targets):
        raise ValueError("unsafe pytest targets")

    script = (
        _VERIFY_TEMPLATE.replace("__TASK__", clean_task)
        .replace("__IMAGE__", image)
        .replace("__TARGETS__", targets)
    )
    code, stdout, stderr = exec_vm(script, timeout=timeout)
    if (code in (125, 255) or (EXEC_BACKEND == "wsl" and code != 0)) and not stdout:
        return TestRunResult(tests=[], exit_code=None, artifact="/ws/pytest-raw.log", harness_error="exec backend failed: " + stderr[:300])

    exit_code = None
    lines = stdout.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("EXIT:"):
            try:
                exit_code = int(lines[i].split(":", 1)[1])
            except ValueError:
                pass
            lines = lines[:i]
            break

    tests = parse_pytest("\n".join(lines))
    harness_error = None
    if "INTERNALERROR" in stdout or ("no tests ran" in stdout.lower() and not tests):
        harness_error = stdout.strip()[:500]
    return TestRunResult(tests=tests, exit_code=exit_code, artifact="/ws/pytest-raw.log", harness_error=harness_error)


# ---- Java 验证栈（ADR-035）：镜像包装 + mvn -o 加固跑测 + surefire 回读 ----

# Java 加固验证模板：非 root agent + 断网旗（--network none）+ mvn -o（Maven
# 原生离线：依赖解析被 -Dmaven.repo.local=/opt/m2 锁死——只读 root 所有仓库，
# agent 只写 target/，classpath 污染面 = Python 侧 venv 防线的 Java 对称物）+
# -nsu（快照不更新，确定性）。跑前清上一轮 surefire 报告（轮间确定性）；
# XML 报告经 bind-mount 落工作区，由同脚本 cat 回读（stdin 纪律：脚本走
# exec_vm 的 stdin，argv 恒为纯常量）。
# 跑前放权（t63 冒烟实测：wsl 默认用户 root，工作区文件 root 属主——maven
# 必须写 target/，容器内 agent(uid 1000) 对只读挂载直接编译失败）。
# 放权面 = **仅 target/ + 工作区根目录的写位**（安全审计 2026-11-22 收窄）：
# 早期版本曾 `find ... -exec chmod a+rwX` 全量放权（.git prune）——那把保护面
# 也放开了：容器内被测代码可改写 VM 侧测试/pom，且 sync 只推 staging 变更、
# 被篡改文件跨轮存活 → 下一轮编译被篡改的金标准测试 = 假 pass 通道。现在
# src/tests/pom/.git 保持 root 只读，maven 的唯一合法写面就是 target/。
_MVN_VERIFY_TEMPLATE = (
    "cd ~/litmus/workspaces && rm -rf __TASK__/target; "
    "chmod a+rwX __TASK__ && mkdir -p __TASK__/target && chmod a+rwX __TASK__/target; "
    "docker run --rm --network none "
    "-v \"$PWD/__TASK__\":/ws -w /ws --user agent -e HOME=/home/agent __IMAGE__ "
    "mvn -o -B -nsu -Dmaven.repo.local=/opt/m2 clean test "
    "> __TASK__/mvn-raw.log 2>&1; ec=$?; cat __TASK__/mvn-raw.log; "
    "for f in __TASK__/target/surefire-reports/TEST-*.xml; do "
    "[ -f \"$f\" ] && echo \"==XML== $f\" && cat \"$f\"; done; echo; echo EXIT:$ec"
    # 注意 `echo;`：surefire XML 末行无换行符——不补空行的话 EXIT 标记会
    # 粘在 </testsuite> 同一行，行首锚定失效、XML 段也变成坏尾（t63 冒烟实测）
)


# _split_exit: 容器脚本输出的 EXIT 标记切分（既有 4 处内联循环的同构提取，
# 仅新代码使用——既有函数零迁移）
def _split_exit(stdout: str) -> tuple[int | None, list[str]]:
    exit_code = None
    lines = stdout.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("EXIT:"):
            try:
                exit_code = int(lines[i].split(":", 1)[1])
            except ValueError:
                pass
            return exit_code, lines[:i]
    return None, lines


# _java_classfile_map: classname → 仓库相对路径（evidence file 绑定用）。
# 无 package 声明的文件以裸类名入映射；同名类多份 = 留空不猜（ctxgov 兜底）
_PACKAGE_RE = re.compile(r"^\s*package\s+([\w.]+)\s*;", re.MULTILINE)


def _java_classfile_map(root: Path) -> dict[str, str]:
    mapping: dict[str, str] = {}
    seen: dict[str, int] = {}
    for path in sorted(Path(root).rglob("*.java")):
        text = path.read_text(encoding="utf-8", errors="replace")
        m = _PACKAGE_RE.search(text)
        cls = (m.group(1) + "." if m else "") + path.stem
        seen[cls] = seen.get(cls, 0) + 1
        mapping[cls] = path.relative_to(root).as_posix()
    return {cls: rel for cls, rel in mapping.items() if seen[cls] == 1}


# ensure_java_base_image: java 基础镜像幂等构建（ensure_base_image 的配方参数化调用）
def ensure_java_base_image() -> str:
    return ensure_base_image(dockerfile=JAVA_BASE_DOCKERFILE, image=JAVA_BASE_IMAGE)


# build_java_repo_image: per-repo java 依赖烤层（pom.xml 坐标即锁，构建期联网）
def build_java_repo_image(task_id: str, fixture_dir: Path, base: str = JAVA_BASE_IMAGE) -> tuple[str, str]:
    """夹具目录（pom.xml + src/）→ 专用镜像。返回 (镜像引用, 镜像内容 hash)。

    与 build_repo_image 的差异（ADR-035）：java 配方烤层需要 src/——烤层
    末步用基线真跑一次 mvn test（-Dmaven.test.failure.ignore=true）把
    surefire 运行时 provider 烤全（go-offline 已知盲区，t63 冒烟实测），
    基线编译不过 = 烤层失败（夹具自检前移到镜像构建）。
    """
    clean = normalize_task_id(task_id)
    if not _BUILD_DIR_SAFE.fullmatch(clean):
        raise ValueError("unsafe build id")
    if not _IMAGE_SAFE.fullmatch(base):
        raise ValueError("unsafe base image")
    fixture_dir = Path(fixture_dir)
    if not (fixture_dir / "pom.xml").is_file():
        raise ValueError("java fixture needs pom.xml")
    image = "repo-" + clean
    build_dir = _BUILD_DIR + "/" + clean
    _write_remote(build_dir + "/Dockerfile", JAVA_REPO_DOCKERFILE.replace("__BASE__", base))
    if EXEC_BACKEND == "wsl":
        _put_file_wsl(build_dir + "/pom.xml", (fixture_dir / "pom.xml").read_bytes())
        code, _, err = exec_vm("mkdir -p " + build_dir + "/src")
        if code != 0:
            raise RuntimeError("java build mkdir failed: " + err[:200])
        _put_dir_wsl(fixture_dir / "src", build_dir + "/src")
    else:
        for rel in ("pom.xml", "src"):
            proc = subprocess.run(
                ["scp", "-r", str(fixture_dir / rel), SSH_TARGET + ":" + build_dir + "/" + rel],
                capture_output=True,
                check=False,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
            if proc.returncode != 0:
                raise RuntimeError("java fixture scp failed: " + proc.stderr[:200])
    code, _, err = exec_vm(_REPO_BUILD_TEMPLATE.replace("__DIR__", build_dir).replace("__IMAGE__", image), timeout=900)
    if code != 0:
        raise RuntimeError("repo image build failed: " + err[:300])
    return image, docker_image_id(image)


# run_mvn_hardened: Java 加固验证（run_pytest_hardened 的 Java 对称物）——
# 非 root + 断网 + mvn -o + surefire XML 回读。evidence_root = agent 世界
# staging（本地），供 classname → 相对路径映射（evidence file 绑定）
def run_mvn_hardened(task_id: str, image: str, timeout: int = 600, evidence_root: Path | None = None) -> TestRunResult:
    clean_task = normalize_task_id(task_id)
    if not _SHELL_SAFE.fullmatch(clean_task):
        raise ValueError("unsafe task id for docker path")
    if not _IMAGE_SAFE.fullmatch(image):
        raise ValueError("unsafe image reference")

    script = _MVN_VERIFY_TEMPLATE.replace("__TASK__", clean_task).replace("__IMAGE__", image)
    code, stdout, stderr = exec_vm(script, timeout=timeout)
    if (code in (125, 255) or (EXEC_BACKEND == "wsl" and code != 0)) and not stdout:
        return TestRunResult(tests=[], exit_code=None, artifact="/ws/mvn-raw.log", harness_error="exec backend failed: " + stderr[:300])

    exit_code, lines = _split_exit(stdout)

    # ==XML== 分段回读：标记行之后到下一标记行之间是一份 TEST-*.xml 原文
    xml_texts: list[str] = []
    current: list[str] | None = None
    for line in lines:
        if line.startswith("==XML== "):
            if current:
                xml_texts.append("\n".join(current))
            current = []
            continue
        if current is not None:
            current.append(line)
    if current:
        xml_texts.append("\n".join(current))

    cmap = _java_classfile_map(evidence_root) if evidence_root is not None else {}
    report = parse_surefire_reports(xml_texts, classfile_map=cmap)
    harness_error = None
    if not report.outcomes:
        # 无报告 = 测试没跑成（编译失败/依赖解析失败/离线缺构件）——
        # 判不了行为，只能 unknown；日志尾（==XML== 之前的 maven 输出）=
        # 修复循环的可见事实
        log_tail = []
        for line in lines:
            if line.startswith("==XML== "):
                break
            log_tail.append(line)
        harness_error = ("maven produced no surefire reports (exit " + str(exit_code) + "): ") + "\n".join(log_tail).strip()[-800:]
    return TestRunResult(tests=report.outcomes, exit_code=exit_code, artifact="/ws/mvn-raw.log", harness_error=harness_error)
