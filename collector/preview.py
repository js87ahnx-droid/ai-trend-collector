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
import threading
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from . import robots
from .http import UA
from .sources.base import clean

log = logging.getLogger("collector")

AGENT = UA.split("/")[0]   # robots.txt에서 찾을 이름
MAX_BYTES = 1_000_000
MAX_CHARS = 3000
MAX_HOPS = 4
TIMEOUT = 8          # 요청 한 번의 응답 대기
TOTAL = 20           # 글 하나에 쓰는 총시간
MIN_PARAGRAPH = 40   # 메뉴·버튼 같은 짧은 글자는 뺀다

MAX_DEPTH = 300
# 사이트가 적은 이름을 그대로 믿지 않는다 — 파이썬에는 아주 느린 변환기(punycode 등)도 있다
CHARSETS = {"utf-8", "utf8", "euc-kr", "ks_c_5601-1987", "cp949", "iso-8859-1", "latin-1", "windows-1252", "shift_jis", "euc-jp", "gb2312", "gbk", "big5"}
CHUNK = 16_384

# JSON-LD(따옴표가 \\" 로 이스케이프된 것 포함)의 false·"False"·schema.org/False
PAYWALLED = re.compile(r'isAccessibleForFree[\\"\'\s]{1,9}:[\\"\'\s]{0,9}(?:https?:[\\/]{2,4}schema\.org[\\/]{1,2})?false', re.I)
HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)
DROP = {"script", "style", "noscript", "template", "nav", "header", "footer", "aside", "svg", "button", "iframe"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
BOX = DROP | {"html", "body", "div", "section", "article", "main", "ul", "ol", "dl", "table", "tbody", "tr", "td", "th", "form",
              "fieldset", "figure", "details", "dialog", "blockquote", "pre"}
TEXT = {"p", "li", "h1", "h2", "h3", "blockquote", "pre"}


V6_PUBLIC = ipaddress.ip_network("2000::/3")   # NAT64·사이트 내부용 IPv6은 뺀다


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


def _is_public(ip) -> bool:
    return ip.is_global and not ip.is_multicast and (ip.version == 4 or ip in V6_PUBLIC)


def _lookup(host: str, timeout: float) -> list[str]:
    """이름 풀이에는 제한 시간을 줄 수 없어, 따로 돌리고 기다리는 시간을 제한한다."""
    ips: list[str] = []

    def work():
        try:
            ips.extend(i[4][0] for i in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
        except (OSError, UnicodeError):
            pass

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise Blocked("이름 풀이 시간 초과")
    return ips


def public_ip(host: str, timeout: float = TIMEOUT) -> str:
    """이름을 푼 주소가 모두 공인 IP일 때 첫 주소. 하나라도 내부 주소면 Blocked."""
    ips = _lookup(host, timeout)
    if not ips or not all(_is_public(ipaddress.ip_address(ip)) for ip in ips):
        raise Blocked("공인 IP가 아님")
    return ips[0]


class _Pinned(http.client.HTTPSConnection):
    """검사한 IP로 바로 접속한다 — 검사 뒤에 이름이 다른 주소로 바뀌어도 소용없게."""

    expired = False
    link = None   # 응답을 받으면 self.sock이 비워지므로 끊을 연결을 따로 들고 있는다

    def connect(self):
        end = time.monotonic() + self.timeout
        ip = public_ip(self.host, self.timeout)
        sock = socket.create_connection((ip, 443), max(0.1, end - time.monotonic()))   # 이름 풀이에 쓴 시간은 뺀다
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host, do_handshake_on_connect=False)
        except BaseException:
            sock.close()
            raise
        self.link = self.sock
        if self.expired:
            raise Blocked("시간 초과")
        self.sock.do_handshake()

    def expire(self):
        """총시간이 지나면 연결을 끊는다 — 조금씩 보내며 붙잡는 서버는 소켓 제한 시간에 안 걸린다."""
        self.expired = True
        if self.link is not None:
            try:
                socket.socket.shutdown(self.link, socket.SHUT_RDWR)
            except OSError:
                pass


def request(url: str, deadline: float) -> tuple[int, dict, bytes]:
    """리다이렉트를 따라가지 않는 요청 한 번: (상태, 소문자 헤더, 본문 최대 1MB)."""
    left = min(TIMEOUT, deadline - time.monotonic())
    if left <= 0:
        raise Blocked("시간 초과")
    u = urlsplit(url)
    path = re.sub(r"[^\x21-\x7e]", lambda m: "".join(f"%{b:02X}" for b in m[0].encode()), (u.path or "/") + (f"?{u.query}" if u.query else ""))
    conn = _Pinned(_host(url), timeout=left, context=ssl.create_default_context())
    timer = threading.Timer(left, conn.expire)
    timer.daemon = True
    timer.start()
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
        if conn.expired:
            raise Blocked("시간 초과")
        return r.status, {k.lower(): v for k, v in r.getheaders()}, body
    finally:
        timer.cancel()
        conn.close()


def _open(url: str, deadline: float, check=lambda url: None) -> tuple[int, dict, bytes]:
    """같은 사이트 안에서만 리다이렉트를 따라간다. check는 열기 전에 주소마다 부른다."""
    site = _site(_host(url))
    for _ in range(MAX_HOPS):
        if _site(_host(url)) != site:
            raise Blocked("다른 사이트로 넘어감")
        check(url)
        status, headers, body = request(url, deadline)
        if headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
            raise Blocked("압축된 응답")   # 압축하지 말라고 요청했는데도 온 것 — 규칙 없음으로 잘못 읽지 않게
        if status not in (301, 302, 303, 307, 308):
            return status, headers, body
        to = headers.get("location", "")
        try:
            to = to.encode("latin-1").decode("utf-8")   # 한글이 그대로 든 주소
        except UnicodeError:
            pass
        url = urljoin(url, to)
    raise Blocked("리다이렉트가 너무 많음")


def _robots(deadline: float):
    """robots.txt가 막은 주소면 Blocked. 4xx(없음)는 허용, 그 밖의 실패는 열지 않는다."""
    rules: dict[str, list] = {}

    def check(url: str) -> None:
        host = _host(url)
        if host not in rules:
            status, _, body = _open(f"https://{host}/robots.txt", deadline)
            if status != 200 and not 400 <= status < 500:
                raise Blocked(f"robots.txt 확인 실패 {status}")
            rules[host] = robots.parse(body.decode("utf-8", "replace"), AGENT) if status == 200 else []
        if not robots.allowed(rules[host], url):
            raise Blocked("robots.txt가 막음")

    return check


class _Enough(Exception):
    """더 읽지 않는다 — 그때까지 모은 것만 쓴다."""


class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title = ""
        self.blocks: list[str] = []
        self._size = 0
        self._stack: list[tuple[str, bool]] = []   # (태그, 이 태그부터 안 보이는지)
        self._hidden = 0                           # 스택에서 안 보이는 태그 수
        self._buf: list[str] | None = None

    def _flush(self):
        if self._buf is not None:
            text = clean("".join(self._buf).replace("<", "&lt;"))
            if len(text) >= MIN_PARAGRAPH and text not in self.blocks:
                self.blocks.append(text)
                self._size += len(text) + 1
        self._buf = None
        if self._size > MAX_CHARS:
            raise _Enough

    def _pop_to(self, i: int):
        self._hidden -= sum(h for _, h in self._stack[i:])
        del self._stack[i:]

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)   # HTML에서 <div/>는 닫힌 태그가 아니다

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
        if len(self._stack) >= MAX_DEPTH:
            raise _Enough
        hidden = (tag in DROP or "hidden" in a or a.get("aria-hidden", "").lower() == "true"
                  or bool(HIDDEN_STYLE.search(a.get("style", ""))))
        if tag in ("p", "li") and self._stack and self._stack[-1][0] == tag:   # 닫지 않은 <p>·<li>
            self._pop_to(len(self._stack) - 1)
        self._stack.append((tag, hidden))
        self._hidden += hidden
        if tag in TEXT and not self._hidden:
            self._buf = []

    def handle_endtag(self, tag):
        if tag in TEXT:
            self._flush()
        for i in range(len(self._stack) - 1, -1, -1):
            name, hidden = self._stack[i]
            if name == tag:
                self._pop_to(i)
                break
            # 짝이 안 맞는 닫는 태그가 바깥 상자나 숨긴 상자를 닫지 못하게 — 헷갈리면 숨긴 쪽으로 둔다
            if name in BOX and (hidden or tag not in BOX):
                break

    def handle_data(self, data):
        if self._stack and self._stack[-1][0] == "title" and not self.title:
            self.title = clean(data)
        elif self._buf is not None and not self._hidden:
            self._buf.append(data)


def _marked_paid(html_text: str) -> bool:
    """태그에 붙은 유료 표시: <meta|link|span itemprop="isAccessibleForFree" content|href="…False">, <span itemprop=…>False</span>."""
    for m in re.finditer("isAccessibleForFree", html_text, re.I):
        start = html_text.rfind("<", max(0, m.start() - 300), m.start())
        end = html_text.find(">", m.end(), m.end() + 300)
        if start < 0 or end < 0:
            continue
        tag = html_text[start:end].lower()
        if "itemprop" in tag and ("false" in tag or html_text[end + 1:end + 40].strip().lower().startswith("false")):
            return True
    return False


def extract(html_text: str, deadline: float = float("inf")) -> dict:
    """{title, summary, text} — 화면에 보이는 것만. 유료 글이라고 밝힌 페이지는 문단을 쓰지 않는다."""
    p = _Page()
    try:
        for i in range(0, len(html_text), CHUNK):
            if time.monotonic() > deadline:
                break
            p.feed(html_text[i:i + CHUNK])
        else:
            if len(p.rawdata) <= CHUNK:   # 닫히지 않은 태그가 길게 남았으면 버린다
                p.close()
                p._flush()
    except _Enough:
        pass
    title = clean(p.meta.get("og:title") or p.title)[:300]
    summary = clean(p.meta.get("og:description") or p.meta.get("description") or p.meta.get("twitter:description"))[:1000]
    locked = PAYWALLED.search(html_text) or _marked_paid(html_text) or p.meta.get("article:content_tier", "").lower() in ("locked", "metered")
    text = "" if locked else "\n".join(p.blocks)[:MAX_CHARS]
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
        text = body.decode(charset if charset.lower() in CHARSETS else "utf-8", "replace")
        return extract(text, deadline)
    except Exception as e:
        log.info("공개된 부분을 읽지 못함 %s: %s", url[:120], e)
        return {}
