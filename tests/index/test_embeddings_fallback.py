"""Semantic search degrades; retrieval does not disappear.

An installed-but-unloadable embedding model used to take every query down
with it — out of memory, a truncated model cache, an unusable runtime. Vector
scoring is a ranking improvement, not a precondition for finding anything, so
it now falls back to keyword search and says so once.
"""
from __future__ import annotations

import pytest

from watch_skill.index import embeddings


@pytest.fixture(autouse=True)
def reset_embedding_state():
    """The unavailable flag is process-global; do not leak it between tests."""
    models, unavailable = dict(embeddings._models), embeddings._unavailable
    embeddings._models.clear()
    embeddings._unavailable = False
    yield
    embeddings._models.clear()
    embeddings._models.update(models)
    embeddings._unavailable = unavailable


def test_a_model_that_cannot_load_falls_back_instead_of_raising(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    def explode(*_args, **_kwargs):
        raise MemoryError("bad allocation")

    monkeypatch.setattr(embeddings, "_get_model", embeddings._get_model)
    monkeypatch.setitem(
        __import__("sys").modules, "fastembed",
        type("M", (), {"TextEmbedding": explode})(),
    )

    assert embeddings.embed_texts(["hello"]) is None
    assert embeddings._unavailable is True
    assert "keyword-only" in capsys.readouterr().err


def test_the_failure_is_announced_once_not_per_query(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    def explode(*_args, **_kwargs):
        raise RuntimeError("runtime unusable")

    monkeypatch.setitem(
        __import__("sys").modules, "fastembed",
        type("M", (), {"TextEmbedding": explode})(),
    )
    embeddings.embed_texts(["one"])
    first = capsys.readouterr().err
    embeddings.embed_texts(["two"])
    second = capsys.readouterr().err
    assert "unavailable" in first
    assert second == "", "the warning repeated on every query"


def test_a_missing_dependency_still_reports_the_install_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "fastembed":
            raise ImportError("no module named fastembed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert embeddings.embed_texts(["hello"]) is None
    assert "uv sync --extra index" in capsys.readouterr().err


def test_idle_eviction_protects_in_flight_embed_and_reloads_from_local_cache(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    from watch_skill import config

    monkeypatch.setenv("WATCHSKILL_DATA_DIR", str(tmp_path / "emb_data"))
    monkeypatch.setenv("WATCHSKILL_OFFLINE", "0")
    config.reset_settings()

    embeddings.release_models()
    calls: list[dict[str, object]] = []
    seen_inside_embed: list[int] = []

    class _FakeVec:
        def tolist(self) -> list[float]:
            return [1.0, 0.0]

    class _FakeTextEmbedding:
        def __init__(self, model_name: str, **kwargs):
            calls.append({"model_name": model_name, **kwargs})
            if len(calls) == 1 and kwargs.get("local_files_only") is True:
                raise ValueError("not yet in local cache")

        def embed(self, texts: list[str]):
            seen_inside_embed.append(
                embeddings.release_models_if_idle(0.0, now=999999.0)
            )
            return [_FakeVec() for _ in texts]

    monkeypatch.setitem(
        sys.modules,
        "fastembed",
        type("M", (), {"TextEmbedding": _FakeTextEmbedding})(),
    )

    try:
        out = embeddings.embed_texts(["hello"], model_name="BAAI/bge-small-en-v1.5")
        assert out == [[1.0, 0.0]]
        assert seen_inside_embed == [0], "model was evicted while embed() was active"
        # First load probes local cache first, then falls back to network acquisition on miss.
        assert calls[0]["local_files_only"] is True
        assert calls[1]["local_files_only"] is False

        # Not yet idle -> stays loaded; once past idle window -> drops from _models.
        embeddings._tracker.touch("BAAI/bge-small-en-v1.5", now=100.0)
        assert embeddings.release_models_if_idle(60.0, now=159.0) == 0
        assert "BAAI/bge-small-en-v1.5" in embeddings._models

        assert embeddings.release_models_if_idle(60.0, now=161.0) == 1
        assert embeddings._models == {}

        # Next use after idle eviction uses the warm local cache without re-validating online.
        assert embeddings.embed_texts(["again"], model_name="BAAI/bge-small-en-v1.5") == [[1.0, 0.0]]
        assert calls[2]["local_files_only"] is True
        assert len(calls) == 3
    finally:
        embeddings.release_models()
        config.reset_settings()
