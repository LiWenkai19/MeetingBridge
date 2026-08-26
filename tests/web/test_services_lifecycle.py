"""Resource lifecycle tests for Streamlit application resources."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from apps.web.services import lifecycle


class _FakeConn:
    pass


class _FakeChroma:
    pass


class _FakeEmbedding:
    def __init__(self, settings) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_init_resources_and_close_are_exception_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _FakeConn()
    chroma = _FakeChroma()
    closed: list[str] = []

    monkeypatch.setattr(lifecycle, "open_database", lambda path: conn)
    monkeypatch.setattr(lifecycle, "open_chroma_repo", lambda path: chroma)
    monkeypatch.setattr(lifecycle, "SiliconFlowEmbedding", _FakeEmbedding)
    monkeypatch.setattr(
        lifecycle,
        "reconcile_all",
        lambda *args, **kwargs: SimpleNamespace(scanned=0, chroma_cleaned=0, errors=0),
    )
    monkeypatch.setattr(lifecycle, "close_database", lambda obj: closed.append("sqlite"))
    monkeypatch.setattr(lifecycle, "close_chroma_repo", lambda obj: closed.append("chroma"))

    due_scan_calls: list[object] = []
    monkeypatch.setattr(
        lifecycle,
        "run_due_date_scan",
        lambda conn: due_scan_calls.append(conn),
    )

    settings = SimpleNamespace(data_root="D:/test")
    ctx = lifecycle.init_resources(settings)  # type: ignore[arg-type]
    assert ctx.conn is conn
    assert ctx.chroma is chroma
    assert ctx.startup_reconcile_errors == 0
    assert due_scan_calls == [conn]
    lifecycle.close_resources(ctx)
    assert ctx.emb.closed is True
    assert closed == ["chroma", "sqlite"]


def test_init_resources_rolls_back_partial_open(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _FakeConn()
    closed: list[str] = []
    monkeypatch.setattr(lifecycle, "open_database", lambda path: conn)
    monkeypatch.setattr(
        lifecycle,
        "open_chroma_repo",
        lambda path: (_ for _ in ()).throw(RuntimeError("chroma failed")),
    )
    monkeypatch.setattr(lifecycle, "close_database", lambda obj: closed.append("sqlite"))

    with pytest.raises(RuntimeError, match="chroma failed"):
        lifecycle.init_resources(SimpleNamespace(data_root="D:/test"))  # type: ignore[arg-type]
    assert closed == ["sqlite"]