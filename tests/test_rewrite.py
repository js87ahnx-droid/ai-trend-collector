from datetime import datetime, timezone

from collector import rewrite, store
from tests.test_pipeline import DETAIL, FakeClient, msg

NOW = datetime(2026, 10, 31, 9, 0, tzinfo=timezone.utc)


def stored(i, **kw):
    return {"id": f"hn-{i}", "title": f"t{i}", "url": f"https://ex.com/{i}", "source": "hn", "cat": "tool",
            "headline": f"어려운 헤드라인 {i}", "tag": "무료", "why": "이유", "pick": 5, "buzz": True,
            "detail": DETAIL, "collected_at": store.iso(NOW)} | kw


def test_rewrite_changes_text_only_and_keeps_failures(tmp_path):
    items = [stored(1), stored(2, superseded_by="hn-1", superseded_at=store.iso(NOW)), stored(3)]
    store.save_json(tmp_path / "items.json", store.items_doc(items))

    def answer(kw):
        prompt = kw["messages"][0]["content"]
        if "어려운 헤드라인 3" in prompt:
            return {"bad": True}          # 필드 누락 → 이 글은 그대로
        return DETAIL | {"headline": "쉬운 헤드라인", "why": "쉬운 이유", "buzz": False, "pick": 9,
                         "terms": [{"term": "MCP", "meaning": "연결 방식"}]}

    assert rewrite.main(tmp_path, FakeClient(answer)) == 0
    out = store.load_items(tmp_path / "items.json")
    assert [i["id"] for i in out] == ["hn-1", "hn-2", "hn-3"]
    a, b, c = out
    assert a["headline"] == "쉬운 헤드라인" and a["why"] == "쉬운 이유" and a["pick"] == 9 and "buzz" not in a
    assert a["detail"]["terms"][0]["term"] == "MCP"
    assert a["url"] == "https://ex.com/1" and a["cat"] == "tool" and a["collected_at"] == store.iso(NOW)
    assert b["superseded_by"] == "hn-1"
    assert c["headline"] == "어려운 헤드라인 3" and c["buzz"] is True


def test_rewrite_all_failed_returns_error(tmp_path):
    store.save_json(tmp_path / "items.json", store.items_doc([stored(1)]))
    assert rewrite.main(tmp_path, FakeClient(lambda kw: msg({}, stop_reason="refusal"))) == 1


def test_rewrite_keeps_seen_title_and_empty_cells():
    seen = {"title": "원래 제목", "summary": "어려운 요약", "body": ""}
    it = stored(1, detail=DETAIL | {"points": [], "seen": seen})
    ans = DETAIL | {"headline": "h", "why": "w", "buzz": False, "pick": 1,
                    "seen": {"title": "바뀐 제목", "summary": "쉬운 요약", "body": "지어낸 본문"}}
    out = rewrite.rewrite_one(it, FakeClient(lambda kw: ans))["detail"]
    assert out["seen"] == {"title": "원래 제목", "summary": "쉬운 요약", "body": ""} and out["points"] == []
    broken = rewrite.rewrite_one(it, FakeClient(lambda kw: ans | {"seen": "x"}))["detail"]
    assert broken["seen"] == seen
    plain = rewrite.rewrite_one(stored(2), FakeClient(lambda kw: ans))["detail"]
    assert "seen" not in plain and len(plain["points"]) == 3
    blank = rewrite.rewrite_one(it, FakeClient(lambda kw: ans | {"seen": {"title": "", "summary": "  ", "body": ""}}))["detail"]
    assert blank["seen"] == seen


def test_rewrite_rejects_changed_point_count():
    ans = DETAIL | {"headline": "h", "why": "w", "buzz": False, "pick": 1, "points": ["하나"]}
    out, errors = rewrite.rewrite_all([stored(1)], FakeClient(lambda kw: ans))
    assert out == [stored(1)] and "핵심 개수" in errors[0]
    one = stored(1, detail=DETAIL | {"points": ["하나"]})
    out, errors = rewrite.rewrite_all([one], FakeClient(lambda kw: ans | {"points": ["하나", "둘"]}))
    assert out == [one] and "핵심 개수" in errors[0]
