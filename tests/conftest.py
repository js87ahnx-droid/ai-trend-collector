import pytest

from collector import preview


@pytest.fixture(autouse=True)
def no_page_reads(monkeypatch):
    """테스트가 실제 사이트에 접속하지 않게 — 필요한 테스트만 request를 바꿔 쓴다."""
    def blocked(url, deadline):
        raise preview.Blocked("테스트에서는 열지 않음")

    monkeypatch.setattr(preview, "request", blocked)
