import socket
import threading
import time

import pytest

from collector import preview, robots
from collector.sources.base import clean

LONG = "이 문단은 누구에게나 공개된 본문이라서 정리할 때 자료로 쓸 수 있어야 합니다. 충분히 긴 문장이에요."
HIDE = "가려진 본문은 화면에 보이지 않으므로 절대로 자료에 들어가면 안 됩니다. 길이는 충분히 깁니다."
PAGE = f"""<html><head><title>탭 제목</title><meta property="og:title" content="기사 &amp; 제목">
<meta name="description" content="기사 요약"><style>.a{{}}</style>
<script type="application/ld+json">{{"articleBody":"{HIDE}"}}</script></head>
<body><nav><p>{HIDE}</p></nav><article><p>{LONG}<br><b>굵게</b></p><p>짧음</p>
<div hidden><p>{HIDE}1</p></div><div style="display: none"><p>{HIDE}2</p></div><p aria-hidden="true">{HIDE}3</p>
<ul><li>첫째 {LONG}<li>둘째 {LONG}</ul></article></body></html>"""


def serve(monkeypatch, pages):
    seen = []

    def request(url, deadline):
        seen.append(url)
        got = pages.get(url, (404, {}, b""))
        if isinstance(got, Exception):
            raise got
        return got

    monkeypatch.setattr(preview, "request", request)
    return seen


def html(text, status=200, kind="text/html; charset=utf-8"):
    return status, {"content-type": kind}, text.encode()


def test_extract_visible_parts_only():
    out = preview.extract(PAGE)
    assert out["title"] == "기사 & 제목" and out["summary"] == "기사 요약"
    assert out["text"].splitlines() == [f"{LONG} 굵게", f"첫째 {LONG}", f"둘째 {LONG}"]
    assert HIDE not in str(out)


def test_extract_paywalled_page_keeps_title_and_summary_only():
    out = preview.extract(PAGE.replace('{"articleBody"', '{"isAccessibleForFree": "False", "articleBody"'))
    assert out == {"title": "기사 & 제목", "summary": "기사 요약"}


def test_extract_caps_length():
    body = "".join(f"<p>{i} {LONG}</p>" for i in range(200))
    assert len(preview.extract(body)["text"]) == preview.MAX_CHARS


def test_read_ok_and_www_redirect(monkeypatch):
    seen = serve(monkeypatch, {"https://ex.com/a": (301, {"location": "https://www.ex.com/b"}, b""),
                               "https://www.ex.com/b": html(PAGE)})
    assert preview.read("https://ex.com/a")["title"] == "기사 & 제목"
    assert seen == ["https://ex.com/robots.txt", "https://ex.com/a", "https://www.ex.com/robots.txt", "https://www.ex.com/b"]


@pytest.mark.parametrize("answer", [
    html(PAGE, 403), html(PAGE, 500), html("%PDF", kind="application/pdf"), TimeoutError("느림"),
    (302, {"location": "http://ex.com/a"}, b""), (302, {"location": "https://evil.com/a"}, b""),
    (302, {"location": "https://ex.com:8443/a"}, b""), (302, {"location": "https://ex.com/a"}, b""),
])
def test_read_blocked_gives_empty(monkeypatch, answer):
    seen = serve(monkeypatch, {"https://ex.com/a": answer, "https://evil.com/a": html(PAGE), "http://ex.com/a": html(PAGE)})
    assert preview.read("https://ex.com/a") == {}
    assert not any("evil" in u or u.startswith("http:") or "8443" in u for u in seen)


@pytest.mark.parametrize("robots, opened", [
    (html("User-agent: *\nDisallow: /", kind="text/plain"), False),
    (html("User-agent: *\nDisallow: /private", kind="text/plain"), True),
    (html("", 503), False), (html("", 403), True), (TimeoutError("느림"), False),
])
def test_robots(monkeypatch, robots, opened):
    seen = serve(monkeypatch, {"https://ex.com/robots.txt": robots, "https://ex.com/a": html(PAGE)})
    assert bool(preview.read("https://ex.com/a")) is opened
    assert ("https://ex.com/a" in seen) is opened


@pytest.mark.parametrize("ips, ok", [
    (["93.184.216.34"], True), (["10.0.0.1"], False), (["127.0.0.1"], False), (["169.254.169.254"], False),
    (["93.184.216.34", "10.0.0.1"], False), (["::1"], False), (["fd00::1"], False), (["2606:4700::1"], True), ([], False),
    (["64:ff9b::a00:1"], False), (["fec0::1"], False), (["224.0.0.1"], False),
])
def test_public_ip_only(monkeypatch, ips, ok):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", (ip, 443)) for ip in ips])
    if ok:
        assert preview.public_ip("ex.com") == ips[0]
    else:
        with pytest.raises(preview.Blocked):
            preview.public_ip("ex.com")


def test_total_time_limit(monkeypatch):
    monkeypatch.undo()   # 실제 request — 시간이 지났으면 접속하기 전에 멈춘다
    with pytest.raises(preview.Blocked):
        preview.request("https://ex.com/a", time.monotonic() - 1)


@pytest.mark.parametrize("head", [b"", b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\nTransfer-Encoding: chunked\r\n\r\n"])
def test_dripping_server_is_cut_at_deadline(monkeypatch, head):
    """헤더나 본문을 한 글자씩 흘려보내며 붙잡는 서버도 총시간에 끊는다."""
    monkeypatch.undo()
    ours, theirs = socket.socketpair()
    stop = threading.Event()

    def drip():
        try:
            theirs.sendall(head)
            while not stop.wait(0.1):
                theirs.sendall(b"1")
        except OSError:
            pass

    def connect(self):
        ours.settimeout(self.timeout)
        self.sock = self.link = ours

    monkeypatch.setattr(preview._Pinned, "connect", connect)
    threading.Thread(target=drip, daemon=True).start()
    start = time.monotonic()
    try:
        with pytest.raises(Exception):
            preview.request("https://ex.com/a", start + 1)
        assert time.monotonic() - start < 3
    finally:
        stop.set()
        theirs.close()


@pytest.mark.parametrize("text", [
    "<p>" + "<b>x" * 200_000, "<div><p>" * 120_000, "<b>" * 250 + "</i>" * 240_000, "<!--" * 250_000, "<a " * 300_000,
    '<meta name="description" content="' + "<script " * 120_000 + '">', "<" * 1_000_000, "&" * 1_000_000,
])
def test_crafted_pages_are_fast(text):
    start = time.monotonic()
    preview.extract(text, start + 5)
    clean(text)
    assert time.monotonic() - start < 8


def test_clean_strips_tags_like_before():
    assert clean("a<b>c</b> <script>x<y</script>d &lt;e&gt; 1 < 2") == "a c d <e> 1 < 2"
    assert clean("<STYLE>p{}</style >본문<script>닫히지 않음") == "본문 닫히지 않음"
    assert clean("<>그대로") == "<>그대로" and clean(None) == ""


@pytest.mark.parametrize("body", [
    f"<div hidden><p><div>x</p></div><p>{HIDE}</p></div>", f"<b><div hidden></b><p>{HIDE}</p></div>",
    f"<div hidden/><p>{HIDE}</p></div>", f"<div><aside></div><p>{HIDE}</p></aside></div>",
    f"<div hidden><span></div></span></section><p hidden>{HIDE}</p>",
])
def test_mismatched_tags_do_not_reveal_hidden_text(body):
    assert HIDE not in preview.extract(body).get("text", "")


@pytest.mark.parametrize("mark", [
    '<meta itemprop="isAccessibleForFree" content="False">', '<meta content="false" itemprop="isAccessibleForFree">',
    '<script>{"isAccessibleForFree":"http://schema.org/False"}</script>', r'<script>"{\"isAccessibleForFree\":false}"</script>',
    '<meta property="article:content_tier" content="locked">', '<link itemprop="isAccessibleForFree" href="https://schema.org/False">',
    '<span itemprop="isAccessibleForFree" content="false">x</span>', '<span itemprop="isAccessibleForFree">False</span>',
])
def test_paywall_marks(mark):
    assert "text" not in preview.extract(f"{mark}<p>{LONG}</p>")
    assert "text" in preview.extract(f'<script>{{"isAccessibleForFree": true}}</script><p>{LONG}</p>')


@pytest.mark.parametrize("rules, ok", [
    ("User-agent: *\nDisallow: /*", False), ("User-agent: *\nDisallow: /*.html$", False), ("User-agent: *\nDisallow: /*.htm$", True),
    ("User-agent: *\nAllow: /\nDisallow: /premium/", False), ("User-agent: *\nDisallow: /\nAllow: /premium/", True),
    ("User-agent: *\nAllow: /x\n\nUser-agent: *\nDisallow: /premium", False), ("User-agent: *\nDisallow:", True),
    ("User-agent: ai-trend-collector\nAllow: /\n\nUser-agent: *\nDisallow: /", True),
    ("User-agent: Other\nUser-agent: AI-Trend-Collector\nDisallow: /premium", False),
    ("User-agent: Other\nDisallow: /", True), ("User-agent: *\nDisallow: /*a*a*a*a*a*a*a*a*b$", True),
    ("User-agent: *\nDisallow: /*?q=", False), ("", True), ("User-agent: *\nDisallow: /%70remium", False),
    ("User-agent: *\nDisallow: /x\n" * 5001 + "User-agent: ai-trend-collector\nDisallow: /", False),
])
def test_robots_rules(rules, ok):
    assert robots.allowed(robots.parse(rules, preview.AGENT), "https://ex.com/premium/a.html" + ("?q=1" if "?" in rules else "")) is ok


def test_robots_percent_encoding():
    assert not robots.allowed(robots.parse("User-agent: *\nDisallow: /%ed%95%9c", "a"), "https://ex.com/한글")
    assert not robots.allowed(robots.parse("User-agent: *\nDisallow: /한", "a"), "https://ex.com/%ED%95%9C%EA%B8%80")
    assert not robots.allowed(robots.parse("User-agent: *\nDisallow: /%7Ejoe", "a"), "https://ex.com/~joe")
    assert robots.allowed(robots.parse("User-agent: *\nDisallow: /a%2Fb", "a"), "https://ex.com/a/b")


def test_paywall_mark_after_long_text():
    body = "".join(f"<p>{i} {LONG}</p>" for i in range(100))
    assert "text" not in preview.extract(body + '<meta itemprop="isAccessibleForFree" content="false">')


def test_compressed_robots_is_not_read_as_no_rules(monkeypatch):
    seen = serve(monkeypatch, {"https://ex.com/robots.txt": (200, {"content-encoding": "gzip"}, b"\x1f\x8b"), "https://ex.com/a": html(PAGE)})
    assert preview.read("https://ex.com/a") == {} and "https://ex.com/a" not in seen


def test_slow_name_lookup_is_cut(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: time.sleep(3) or [])
    start = time.monotonic()
    with pytest.raises(preview.Blocked):
        preview.public_ip("ex.com", 0.3)
    assert time.monotonic() - start < 1.5


def test_one_request_cannot_use_whole_budget(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(preview, "TIMEOUT", 0.5)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: time.sleep(3) or [])
    start = time.monotonic()
    with pytest.raises(preview.Blocked):
        preview.request("https://ex.com/a", start + 20)
    assert time.monotonic() - start < 2


def test_clean_keeps_text_in_style_like_tags():
    assert clean("<style-guide>본문</style-guide> 뒤 <style>p{}</style>") == "본문 뒤"


def test_unknown_charset_is_read_as_utf8(monkeypatch):
    big = PAGE + "a" * 900_000
    serve(monkeypatch, {"https://ex.com/a": html(big, kind="text/html; charset=punycode"),
                        "https://ex.com/k": (200, {"content-type": "text/html; charset=EUC-KR"}, PAGE.encode("euc-kr"))})
    start = time.monotonic()
    assert preview.read("https://ex.com/a")["title"] == "기사 & 제목" and time.monotonic() - start < 5
    assert preview.read("https://ex.com/k")["title"] == "기사 & 제목"


def test_redirect_to_raw_korean_path(monkeypatch):
    raw_location = "/글/1".encode().decode("latin-1")   # http.client가 헤더를 읽는 방식
    serve(monkeypatch, {"https://ex.com/a": (302, {"location": raw_location}, b""), "https://ex.com/글/1": html(PAGE)})
    assert preview.read("https://ex.com/a")["title"] == "기사 & 제목"


def test_lookup_and_connect_share_the_limit(monkeypatch):
    waits = []
    monkeypatch.setattr(preview, "public_ip", lambda host, timeout: time.sleep(0.4) or "93.184.216.34")

    def refuse(addr, timeout):
        waits.append(timeout)
        raise OSError("응답 없음")

    monkeypatch.setattr(socket, "create_connection", refuse)
    with pytest.raises(OSError):
        preview._Pinned("ex.com", timeout=1).connect()
    assert waits[0] < 0.7
