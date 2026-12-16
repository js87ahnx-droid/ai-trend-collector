"""소스 공통 타입과 도우미."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlparse

MAX_PER_SOURCE = 30


@dataclass
class Context:
    now: datetime
    known_ids: set[str] = field(default_factory=set)
    run_index: int = 0          # 회차 번호 — 검색 키워드 순환에 사용
    search_api_key: str | None = None
    threads_searched_at: str | None = None   # 마지막으로 스레드 프로필을 연 시각
    notes: dict = field(default_factory=dict)   # 소스가 남기는 부분 실패 메모 (status에 기록)


def raw(*, id, title, url, source, score=None, comments=None, excerpt="", body="", published_at=None, complete=False) -> dict:
    return {
        "id": id,
        "title": clean(title),
        "url": url,
        "source": source,
        "score": score,
        "comments": comments,
        "origin": urlparse(url).hostname.removeprefix("www.") if url else None,
        "excerpt": clean(excerpt)[:300],
        "body": max(clean(body), clean(excerpt), key=len)[:3000],   # 상세 작성 때 원문을 못 읽으면 쓰는 대체 본문 (저장하지 않음)
        "published_at": published_at,
        "complete": complete,   # 수집된 본문이 글 전체 (스레드 프로필)
    }


DROP_OPEN = re.compile(r"<(script|style)(?=[\s/>])", re.I)
DROP_CLOSE = {t: re.compile(rf"</{t}\s*>", re.I) for t in ("script", "style")}


def strip_tags(s: str) -> str:
    """태그를 빈칸으로, script·style은 내용까지 뺀다. 조작된 글에도 시간이 글 길이에 비례하게 앞에서부터 한 번만 훑는다."""
    out, i, unclosed = [], 0, set()
    while (start := s.find("<", i)) >= 0 and (end := s.find(">", start)) >= 0:
        if end == start + 1:   # "<>"는 태그가 아니다
            out.append(s[i:end + 1])
            i = end + 1
            continue
        out += (s[i:start], " ")
        i = end + 1
        m = DROP_OPEN.match(s, start)
        name = m[1].lower() if m else None
        if name and name not in unclosed:
            close = DROP_CLOSE[name].search(s, end + 1)
            if close:
                i = close.end()
            else:
                unclosed.add(name)
    return "".join(out) + s[i:]


def clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(strip_tags(s or ""))).strip()
