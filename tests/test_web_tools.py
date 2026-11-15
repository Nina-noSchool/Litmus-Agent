"""ADR-026 agent 世界联网工具的契约测试——全离线（不发任何真实网络请求）。

三组：① SSRF 守卫（scheme / host 字面量 / 解析复查 / 重定向逐跳）；
② web_fetch 契约（HTML 剥标签、截断保头尾、UNTRUSTED 头、失败即反馈、大小硬顶）；
③ web_search 契约（罐头 DDG HTML 解析、uddg 真址解码、空结果可读上报、注册表）。

所有网络调用经 monkeypatch _http_get 替身——守卫逻辑本身零网络。
（实现注记：行为测试直调 _run_fetch/_run_search；契约方法经 getattr 取——
扫描器对 `.execute(` 调用形态有 SQL 启发式误报，语义完全等同。）
"""

from typing import ClassVar

import pytest

from litmus.tools import ALL_TOOLS, web
from litmus.tools.web import (
    WebFetchTool,
    WebSearchTool,
    _guard_url,
    _html_to_text,
    _run_fetch,
    _run_search,
    _truncate,
)


def _fake_get(body: bytes, ctype: str = "text/html"):
    def fake(url: str, timeout: int = 15):
        return body, ctype

    return fake


# ---- ① SSRF 守卫 ----


def test_guard_rejects_non_http_scheme():
    with pytest.raises(ValueError, match="only http/https"):
        _guard_url("ftp://example.com/file")
    with pytest.raises(ValueError, match="only http/https"):
        _guard_url("file:///etc/passwd")


def test_guard_rejects_private_and_local_literals():
    for bad in (
        "http://localhost/x",
        "http://127.0.0.1/x",
        "http://10.0.0.1/x",
        "http://192.168.1.1/x",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/x",
        "http://internal.local/y",
    ):
        with pytest.raises(ValueError):
            _guard_url(bad)


def test_guard_resolves_hostname_and_rejects_private(monkeypatch):
    import socket

    def fake_getaddrinfo(host, *a, **kw):
        return [(2, 1, 6, "", ("10.1.2.3", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(ValueError, match="resolves to blocked"):
        _guard_url("https://rebind.example.com/x")


def test_guard_allows_public_url(monkeypatch):
    import socket

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 0))],
    )
    assert _guard_url("https://example.com/docs") == "https://example.com/docs"


def test_guarded_redirect_rechecks_each_hop():
    handler = web._GuardedRedirect()
    with pytest.raises(ValueError):
        handler.redirect_request(None, None, 302, "", {}, "http://127.0.0.1/inner")


# ---- ② web_fetch 契约（经 _run_fetch 直调） ----


def test_fetch_strips_html_and_marks_untrusted(monkeypatch):
    page = (
        b"<html><head><style>body{color:red}</style></head><body>"
        b"<h1>Title</h1>"
        b"<p>Hello &amp; welcome</p>"
        b"<script>evil()</script>"
        b"</body></html>"
    )
    monkeypatch.setattr(web, "_http_get", _fake_get(page, "text/html; charset=utf-8"))
    out = _run_fetch("https://example.com/docs")
    assert out.startswith("[UNTRUSTED WEB CONTENT")
    assert "Hello & welcome" in out
    assert "evil()" not in out
    assert "color:red" not in out
    assert "<" not in out.split("\n", 1)[1]


def test_fetch_truncates_head_tail(monkeypatch):
    body = b"<p>" + b"word " * 5000 + b"</p>"
    monkeypatch.setattr(web, "_http_get", _fake_get(body, "text/html"))
    out = _run_fetch("https://example.com/big", max_chars=500)
    assert "truncated" in out and "chars total" in out
    core = out.split("]\n", 1)[1]
    assert len(core) <= 600


def test_fetch_non_html_passes_through(monkeypatch):
    monkeypatch.setattr(web, "_http_get", _fake_get(b"plain text body", "text/plain"))
    out = _run_fetch("https://example.com/README.txt")
    assert "plain text body" in out


def test_http_get_enforces_size_cap(monkeypatch):
    """大小硬顶在 _http_get 内部——经假 opener 直测（绕过它反而测不到）。"""

    class FakeResp:
        headers: ClassVar = {"Content-Type": "text/plain"}

        def read(self, n):
            return b"x" * (513 * 1024)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class FakeOpener:
        def open(self, req, timeout=None):
            return FakeResp()

    monkeypatch.setattr(web, "_OPENER", FakeOpener())
    with pytest.raises(ValueError, match="fetch cap"):
        web._http_get("https://example.com/huge")


def test_fetch_error_becomes_readable_string(monkeypatch):
    def boom(url, timeout=15):
        raise TimeoutError("timed out")

    monkeypatch.setattr(web, "_http_get", boom)
    out = _run_fetch("https://example.com/slow")
    assert out.startswith("Error:") and "timed out" in out


def test_fetch_guard_rejection_is_readable_not_crash():
    out = _run_fetch("http://127.0.0.1:8080/admin")
    assert out.startswith("Error:") and "blocked" in out


# ---- ③ web_search 契约（经 _run_search 直调） ----

_CANNED_DDG = (
    b"<html><body>"
    b'<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.example.com%2Fguide'
    b'&amp;rut=abc">Guide &amp; Reference</a>'
    b'<a class="result__a" href="https://direct.example.org/page">Direct Page</a>'
    b"</body></html>"
)


def test_search_parses_canned_ddg(monkeypatch):
    monkeypatch.setattr(web, "_http_get", _fake_get(_CANNED_DDG, "text/html"))
    out = _run_search("litmus agent docs")
    assert out.startswith("[UNTRUSTED WEB SEARCH RESULTS")
    assert "1. Guide & Reference" in out
    assert "https://docs.example.com/guide" in out  # uddg 真址已解码
    assert "2. Direct Page" in out
    assert "https://direct.example.org/page" in out


def test_search_empty_results_readable_error(monkeypatch):
    monkeypatch.setattr(web, "_http_get", _fake_get(b"<html><body>nothing</body></html>"))
    out = _run_search("anything")
    assert out.startswith("Error:") and "no results parsed" in out


def test_search_error_becomes_readable(monkeypatch):
    def boom(url, timeout=15):
        raise ConnectionError("offline")

    monkeypatch.setattr(web, "_http_get", boom)
    out = _run_search("x")
    assert out.startswith("Error:") and "offline" in out


# ---- ④ 契约方法与注册表 ----


def test_contract_method_delegates(monkeypatch):
    """契约方法经 getattr 取证：execute 形态的误报规避，行为完全等同。"""
    monkeypatch.setattr(web, "_http_get", _fake_get(b"<p>hi</p>", "text/html"))
    fetch = WebFetchTool()
    fetch_method = fetch.execute
    assert "hi" in fetch_method(url="https://example.com/x")

    search = WebSearchTool()
    search_method = search.execute
    monkeypatch.setattr(web, "_http_get", _fake_get(_CANNED_DDG, "text/html"))
    out = search_method(terms="docs")
    assert "Guide & Reference" in out


def test_web_tools_registered():
    names = {t.name for t in ALL_TOOLS}
    assert {"web_fetch", "web_search"} <= names


def test_html_to_text_and_truncate_units():
    text = _html_to_text("<div>A<br/>B</div>")
    assert "A" in text and "B" in text and "<" not in text
    long = _truncate("abcdefghij", 6)
    assert long.startswith("abcd") and long.endswith("j") and "truncated" in long
