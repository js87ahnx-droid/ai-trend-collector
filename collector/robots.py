"""robots.txt 해석 (RFC 9309) — `*`·`$`, 가장 긴 규칙 우선, 흩어진 묶음 합치기.
표준 라이브러리 RobotFileParser는 이 셋을 처리하지 못해 막힌 주소를 허용으로 본다."""
from __future__ import annotations

import re
from urllib.parse import quote, urlsplit

MAX_RULES = 5000


UNRESERVED = re.compile(r"[A-Za-z0-9._~-]")


def _norm(path: str) -> str:
    """같은 주소는 같은 글자로: 안 바꿔도 될 글자는 풀고, 나머지 %xx는 대문자로."""
    def one(m):
        ch = chr(int(m[1], 16))
        return ch if UNRESERVED.match(ch) else "%" + m[1].upper()

    return re.sub(r"%([0-9A-Fa-f]{2})", one, quote(path, safe="/%?&=*$;:@!'(),+~#[]-._"))


def _match(pattern: str, path: str) -> bool:
    """`*`는 아무 글자열, 끝의 `$`는 주소 끝. 되짚기 없이 앞에서부터 한 번만 찾는다."""
    end = pattern.endswith("$")
    parts = (pattern[:-1] if end else pattern).split("*")
    if not path.startswith(parts[0]):
        return False
    pos = len(parts[0])
    if len(parts) == 1:
        return not end or pos == len(path)
    for part in parts[1:-1]:
        i = path.find(part, pos)
        if i < 0:
            return False
        pos = i + len(part)
    last = parts[-1]
    return len(path) - len(last) >= pos and path.endswith(last) if end else path.find(last, pos) >= 0


def parse(text: str, agent: str) -> list[tuple[bool, str]]:
    """agent에 적용되는 (허용 여부, 경로 무늬). 이름이 적힌 묶음이 있으면 그것만, 없으면 `*` 묶음."""
    agent = agent.lower()
    mine, common, named = [], [], False
    current: set[str] = set()
    in_rules = False
    for line in text.lstrip("\ufeff").splitlines():
        key, sep, value = line.split("#", 1)[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if not sep:
            continue
        if key == "user-agent":
            if in_rules:
                current, in_rules = set(), False
            current.add(value.split("/")[0].strip().lower())
            named = named or agent in current
        elif key in ("allow", "disallow"):
            in_rules = True
            if value:
                rule = (key == "allow", _norm(value))
                if agent in current and len(mine) < MAX_RULES:
                    mine.append(rule)
                if "*" in current and len(common) < MAX_RULES:
                    common.append(rule)
    return mine if named else common


def allowed(rules: list[tuple[bool, str]], url: str) -> bool:
    u = urlsplit(url)
    path = _norm((u.path or "/") + (f"?{u.query}" if u.query else ""))
    hits = [(len(pattern), ok) for ok, pattern in rules if _match(pattern, path)]
    return max(hits)[1] if hits else True   # 길이가 같으면 허용이 이긴다
