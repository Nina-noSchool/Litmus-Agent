"""凭证与密钥守卫（ADR-030）：入口路径守卫 / 命令触及检查 / URL 出口检测 / 落账脱敏。

三层闭环的共享实现（read/bash = 入口，web = 出口，session = 账面）：
- **入口**：read/bash 对凭证类路径默认拒绝——防意外泄露与低对抗绕行，
  不防刻意绕过（对抗级需要沙箱，H4：Windows 平台共识降级为审批）；
- **出口**：URL 的查询串/片段携带密钥形态（sk-/ghp_/AKIA/JWT/PEM 头或
  长高熵段）即拒——GET 参数天生可以夹带数据，web_fetch 的合法功能
  同时是外传通道，出口检测是 ADR-030 自检揪出的原方案遗漏；
- **账面**：已知格式正则 + 熵启发式（仅对含 key 类关键词的行生效，
  降低对哈希/base64 的误伤）。

豁免：.example / .sample / .template 后缀（样例文件可读）。
"""

import re

_EXACT_CRED_NAMES = frozenset({
    ".env", ".netrc", "credentials", "id_rsa", "id_ed25519", "id_ecdsa",
})
_CRED_EXT_RE = re.compile(r"\.(pem|key|p12|pfx)$", re.IGNORECASE)
_SAFE_SUFFIX_RE = re.compile(r"\.(example|sample|template)$", re.IGNORECASE)

_SECRET_FORM_RE = re.compile(
    r"(sk-[A-Za-z0-9]{16,}"
    r"|ghp_[A-Za-z0-9]{30,}"
    r"|gho_[A-Za-z0-9]{30,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}"
    r"|-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----)"
)
_KEYISH_RE = re.compile(r"(?i)(api[_ -]?key|token|secret|password|authorization|bearer)")
_LONG_RUN_RE = re.compile(r"[A-Za-z0-9_+/=-]{28,}")


def _cred_name(name: str) -> bool:
    """文件名级判定：精确名单 + 前缀族 + 密钥扩展名。"""
    if _SAFE_SUFFIX_RE.search(name):
        return False  # .env.example 一类样例文件可读
    base = name.lower()
    if base == ".env" or base.startswith(".env."):
        return True
    if base.startswith(("credentials", "id_rsa", "id_ed25519", "id_ecdsa")):
        return True
    return bool(_CRED_EXT_RE.search(name))


def is_credential_path(path: str) -> bool:
    """入口守卫：路径是否指向凭证文件（.env/credentials/密钥族）。"""
    p = str(path).strip().strip("\"'")
    name = p.replace("\\", "/").split("/")[-1]
    return _cred_name(name)


def touches_credentials(command: str) -> bool:
    """命令触及检查：命令串中出现凭证路径 token（覆盖 cat/type/cp 等间接读取）。

    token 形态 = 界定符（空白/引号/管道等）之间的凭证名或密钥扩展名；
    误伤可接受（.example 豁免仍在），漏报方向已由出口检测兜底。
    """
    for m in re.finditer(
        r"(?:^|[\s'\";|&=`(])(\.env(?:\.[\w.-]+)*|credentials|id_rsa|id_ed25519|id_ecdsa)"
        r"(?=$|[\s'\";|&=`)])",
        command,
        re.IGNORECASE,
    ):
        if not _SAFE_SUFFIX_RE.search(m.group(1)):
            return True
    return bool(_CRED_EXT_RE.search(command))


def url_has_secret(url: str) -> bool:
    """出口检测：URL 是否携带密钥形态（查询串/片段中的已知格式或长高熵段）。"""
    if _SECRET_FORM_RE.search(url):
        return True
    tail = url.split("?", 1)[-1]
    return ("?" in url or "#" in url) and bool(_LONG_RUN_RE.search(tail))


def redact(text: str) -> str:
    """落账脱敏：已知格式正则全量替换 + 熵启发式仅作用于含 key 类关键词的行。"""
    out = _SECRET_FORM_RE.sub("[REDACTED]", text)
    lines = out.splitlines()
    for i, ln in enumerate(lines):
        if _KEYISH_RE.search(ln):
            lines[i] = _LONG_RUN_RE.sub("[REDACTED]", ln)
    return "\n".join(lines)
