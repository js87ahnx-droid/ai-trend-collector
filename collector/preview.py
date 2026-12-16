"""원문 페이지에서 누구에게나 공개된 부분(제목·요약·보이는 문단)만 읽는다. 저장하지 않고 상세 작성 자료로만 쓴다.

막힌 곳은 우회하지 않는다: 수집기 이름으로 한 번만 요청하고, 로그인·쿠키·사본을 쓰지 않으며, 403·robots 금지면 빈 결과를 준다.
남이 고른 주소를 여는 것이므로 https 443, 공인 IP, 같은 사이트(www 짝 포함)만 허용한다.
"""
from __future__ import annotations

import http.client
import ipaddress
import logging
import re
import socket
import ssl
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from .http import UA
from .sources.base import clean

log = logging.getLogger("collector")

MAX_BYTES = 1_000_000
MAX_CHARS = 3000
MAX_HOPS = 4
TIMEOUT = 8          # 요청 한 번의 응답 대기
TOTAL = 20           # 글 하나에 쓰는 총시간
MIN_PARAGRAPH = 40   # 메뉴·버튼 같은 짧은 글자는 뺀다

PAYWALLED = re.compile(r'"isAccessibleForFree"\s*:\s*"?false', re.I)
HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)
DROP = {"script", "style", "noscript", "template", "nav", "header", "footer", "aside", "svg", "button", "iframe"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
TEXT = {"p", "li", "h1", "h2", "h3", "blockquote", "pre"}


class Blocked(Exception):
    pass


def _host(url: str) -> str:
    """https·443·도메인 이름인 주소의 호스트. 아니면 Blocked."""
    u = urlsplit(url)
    if u.scheme != "https" or u.port not in (None, 443) or u.username or not u.hostname:
        raise Blocked("열지 않는 주소 모양")
    return u.hostname.lower().rstrip(".").encode("idna").decode("ascii")


def _site(host: str) -> str:
    return host.removeprefix("www.")


def public_ip(host: str) -> str:
    """이름을 푼 주소가 모두 공인 IP일 때 첫 주소. 하나라도 내부 주소면 Blocked."""
    ips = [i[4][0] for i in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
    if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
        raise Blocked("공인 IP가 아님")
    return ips[0]


class _Pinned(http.client.HTTPSConnection):
    """검사한 IP로 바로 접속한다 — 검사 뒤에 이름이 다른 주소로 바뀌어도 소용없게."""

    def connect(self):
        sock = socket.create_connection((public_ip(self.host), 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


def request(url: str, deadline: float) -> tuple[int, dict, bytes]:
    """리다이렉트를 따라가지 않는 요청 한 번: (상태, 소문자 헤더, 본문 최대 1MB)."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise Blocked("시간 초과")
    u = urlsplit(url)
    path = re.sub(r"[^\x21-\x7e]", lambda m: "".join(f"%{b:02X}" for b in m[0].encode()), (u.path or "/") + (f"?{u.query}" if u.query else ""))
    conn = _Pinned(_host(url), timeout=min(TIMEOUT, left), context=ssl.create_default_context())
    try:
        conn.request("GET", path, headers={"User-Agent": UA, "Accept": "text/html,text/plain;q=0.8", "Accept-Encoding": "identity"})
        r = conn.getresponse()
        body = b""
        while len(body) < MAX_BYTES:
            if time.monotonic() > deadline:
                raise Blocked("시간 초과")
            chunk = r.read1(min(65536, MAX_BYTES - len(body)))
            if not chunk:
                break
            body += chunk
        return r.status, {k.lower(): v for k, v in r.getheaders()}, body
    finally:
        conn.close()


def _open(url: str, deadline: float, check=lambda url: None) -> tuple[int, dict, bytes]:
    """같은 사이트 안에서만 리다이렉트를 따라간다. check는 열기 전에 주소마다 부른다."""
    site = _site(_host(url))
    for _ in range(MAX_HOPS):
        if _site(_host(url)) != site:
            raise Blocked("다른 사이트로 넘어감")
        check(url)
        status, headers, body = request(url, deadline)
        if status not in (301, 302, 303, 307, 308):
            return status, headers, body
        url = urljoin(url, headers.get("location", ""))
    raise Blocked("리다이렉트가 너무 많음")


def _robots(deadline: float):
    """robots.txt가 막은 주소면 Blocked. 4xx(없음)는 허용, 그 밖의 실패는 열지 않는다."""
    rules: dict[str, RobotFileParser] = {}

    def check(url: str) -> None:
        host = _host(url)
        if host not in rules:
            status, _, body = _open(f"https://{host}/robots.txt", deadline)
            rp = RobotFileParser()
            if status == 200:
                rp.parse(body.decode("utf-8", "replace").lstrip("\ufeff").splitlines())
            elif 400 <= status < 500:
                rp.parse([])
            else:
                raise Blocked(f"robots.txt 확인 실패 {status}")
            rules[host] = rp
        if not rules[host].can_fetch(UA, url):
            raise Blocked("robots.txt가 막음")

    return check


class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title = ""
        self.blocks: list[str] = []
        self._stack: list[tuple[str, bool]] = []   # (태그, 이 태그부터 안 보이는지)
        self._buf: list[str] | None = None

    def _hidden(self) -> bool:
        return any(h for _, h in self._stack)

    def _flush(self):
        if self._buf is not None:
            text = clean("".join(self._buf).replace("<", "&lt;"))
            if len(text) >= MIN_PARAGRAPH and text not in self.blocks:
                self.blocks.append(text)
        self._buf = None

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and a.get("content"):
                self.meta.setdefault(key, a["content"])
        if tag in VOID:
            if tag == "br" and self._buf is not None:
                self._buf.append(" ")
            return
        if tag in TEXT:
            self._flush()
        hidden = (tag in DROP or "hidden" in a or a.get("aria-hidden", "").lower() == "true"
                  or bool(HIDDEN_STYLE.search(a.get("style", ""))))
        if tag in ("p", "li") and self._stack and self._stack[-1][0] == tag:   # 닫지 않은 <p>·<li>
            self._stack.pop()
        self._stack.append((tag, hidden))
        if tag in TEXT and not self._hidden():
            self._buf = []

    def handle_endtag(self, tag):
        if tag in TEXT:
            self._flush()
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                break

    def handle_data(self, data):
        if self._stack and self._stack[-1][0] == "title" and not self.title:
            self.title = clean(data)
        elif self._buf is not None and not self._hidden():
            self._buf.append(data)

    def close(self):
        super().close()
        self._flush()


def extract(html_text: str) -> dict:
    """{title, summary, text} — 화면에 보이는 것만. 유료 글이라고 밝힌 페이지는 문단을 쓰지 않는다."""
    p = _Page()
    p.feed(html_text)
    p.close()
    title = clean(p.meta.get("og:title") or p.title)[:300]
    summary = clean(p.meta.get("og:description") or p.meta.get("description") or p.meta.get("twitter:description"))[:1000]
    text = "" if PAYWALLED.search(html_text) else "\n".join(p.blocks)[:MAX_CHARS]
    return {k: v for k, v in (("title", title), ("summary", summary), ("text", text)) if v}


def read(url: str) -> dict:
    """공개된 부분. 막혔거나 실패하면 {} — 예외를 내지 않는다."""
    deadline = time.monotonic() + TOTAL
    try:
        status, headers, body = _open(url, deadline, _robots(deadline))
        kind = headers.get("content-type", "").lower()
        if status != 200 or "html" not in kind:
            raise Blocked(f"HTTP {status} {kind[:40]}")
        m = re.search(r"charset=[\"']?([\w-]+)", kind) or re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", body[:4096], re.I)
        charset = (m[1] if isinstance(m[1], str) else m[1].decode()) if m else "utf-8"
        try:
            text = body.decode(charset, "replace")
        except LookupError:
            text = body.decode("utf-8", "replace")
        return extract(text)
    except Exception as e:
        log.info("공개된 부분을 읽지 못함 %s: %s", url[:120], e)
        return {}
