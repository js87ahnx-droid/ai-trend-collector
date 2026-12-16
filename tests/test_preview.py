import socket
import time

import pytest

from collector import preview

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
