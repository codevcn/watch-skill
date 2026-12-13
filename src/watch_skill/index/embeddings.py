"""Local text embeddings via fastembed (ONNX MiniLM-class; no torch).

The default model is multilingual: same 384 dims and interface as the
English-only all-MiniLM-L6-v2 it replaced, but it actually retrieves
Arabic/Russian/Hindi/Chinese — including cross-lingual (English question
over an Arabic transcript). Benchmark in docs/DECISIONS.md.

Degrades loudly: when fastembed is not installed, the index still works with
FTS5 keyword search only — hybrid retrieval just loses its vector half.
"""
from __future__ import annotations

import gc
import os
import struct
import sys
import threading
from pathlib import Path

from watch_skill.errors import WatchSkillError
from watch_skill.models.lifecycle import CacheIdleTracker

MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
_models: dict[str, object] = {}
_unavailable = False
_locally_cached: set[str] = set()
_tracker = CacheIdleTracker()
_warmup_state = threading.local()


def _import_native_stack() -> bool:
    """Import native embedding dependencies on the calling thread once."""
    global _unavailable
    # OpenBLAS pre-allocates 32 MB buffers per worker thread at numpy import;
    # clamping to 1 avoids ~224 MB of idle commit on 8-core hosts.
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    with _tracker.lock:
        if _unavailable:
            return False
        try:
            import fastembed  # noqa: F401, PLC0415
            import huggingface_hub  # noqa: F401, PLC0415
            import numpy  # noqa: F401, PLC0415
            import onnxruntime  # noqa: F401, PLC0415
            import tokenizers  # noqa: F401, PLC0415
        except ImportError:
            _unavailable = True
            print(
                "[watch-skill] fastembed not installed — keyword-only search "
                '(install with `pip install "watch-skill[index]"`, or `uv sync --extra '
                'index` from a checkout)',
                file=sys.stderr,
            )
            return False
        except Exception as exc:  # noqa: BLE001
            _unavailable = True
            print(
                f"[watch-skill] embedding stack unavailable ({type(exc).__name__}: "
                f"{exc}) — falling back to keyword-only search",
                file=sys.stderr,
            )
            return False
        return True


def _get_model(name: str):
    global _unavailable
    from watch_skill.config import get_settings  # noqa: PLC0415
    from watch_skill.policy import get_policy  # noqa: PLC0415

    settings = get_settings()
    local_only = settings.cost_policy == "offline_only"
    try:
        policy = get_policy()
        local_only = local_only or policy.offline or not policy.allow_source_network
    except Exception:
        pass

    with _tracker.lock:
        if name in _models or _unavailable:
            existing = _models.get(name)
            if existing is not None:
                _tracker.touch(name)
            return existing
        try:
            import warnings  # noqa: PLC0415

            os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
            from fastembed import TextEmbedding  # noqa: PLC0415

            cache_dir = str(settings.data_dir / "models" / "fastembed")
            with warnings.catch_warnings():
                # informational pooling-change notice; the multilingual bench in
                # docs/DECISIONS.md was measured on the current (mean) pooling
                warnings.filterwarnings("ignore", message=".*mean pooling.*")
                try:
                    # Always try local-only cache first so cached models never hit download paths.
                    _models[name] = TextEmbedding(
                        model_name=name,
                        cache_dir=cache_dir,
                        local_files_only=True,
                    )
                except Exception:
                    if local_only:
                        raise
                    from watch_skill.health.storage import (  # noqa: PLC0415
                        reserve_storage,
                        rollback_new_children,
                        safe_dir_bytes,
                    )
                    from watch_skill.policy import Channel, guard_egress  # noqa: PLC0415

                    guard_egress(Channel.SOURCE)
                    cache_p = Path(cache_dir)
                    est_model_bytes = 95 * 1024 * 1024
                    before_entries = {p.name for p in cache_p.iterdir()} if cache_p.is_dir() else set()
                    before_rel = (
                        {p.relative_to(cache_p).as_posix() for p in cache_p.rglob("*")}
                        if cache_p.is_dir()
                        else set()
                    )
                    with reserve_storage(
                        estimated_bytes=est_model_bytes,
                        purpose="embedding_model_download",
                        tracked_paths=[cache_p],
                    ) as emb_lease:
                        loaded_model = TextEmbedding(
                            model_name=name,
                            cache_dir=cache_dir,
                            local_files_only=False,
                        )
                        try:
                            emb_lease.renew(planned_total_bytes=safe_dir_bytes(cache_p))
                        except WatchSkillError:
                            rollback_new_children(cache_p, before_entries)
                            if cache_p.is_dir():
                                for added in sorted(
                                    cache_p.rglob("*"),
                                    key=lambda item: len(item.parts),
                                    reverse=True,
                                ):
                                    if added.relative_to(cache_p).as_posix() not in before_rel:
                                        if added.is_dir():
                                            added.rmdir()
                                        else:
                                            added.unlink(missing_ok=True)
                            raise
                        _models[name] = loaded_model
                _tracker.touch(name)
                _locally_cached.add(name)
        except WatchSkillError:
            raise
        except ImportError:
            _unavailable = True
            print(
                "[watch-skill] fastembed not installed — keyword-only search "
                '(install with `pip install "watch-skill[index]"`, or `uv sync --extra '
                'index` from a checkout)',
                file=sys.stderr,
            )
        except Exception as exc:  # noqa: BLE001
            # Installed but unloadable: out of memory, a truncated model cache, a
            # runtime the CPU cannot use, or offline mode without a local cache.
            # Semantic search is a ranking improvement, not a precondition for
            # retrieval, so degrade to keyword-only rather than taking every query
            # down with it. Announced once, on stderr, because silently worse
            # results are their own bug.
            if not local_only:
                _unavailable = True
            print(
                f"[watch-skill] embedding model unavailable ({type(exc).__name__}: "
                f"{exc}) — falling back to keyword-only search",
                file=sys.stderr,
            )
        return _models.get(name)


def warm_native_imports(*, preload_weights: bool = True) -> None:
    """Import the native-extension stack on the calling thread, before serving.

    Both servers in this project answer requests on worker threads: FastMCP
    runs sync tools in a pool, and the Bridge owns a bounded pool of its own.
    The embedding stack (fastembed -> numpy -> onnxruntime) is imported lazily
    at its call sites, so the first import lands inside a worker — where
    loading the numpy C extension deadlocks and never returns.

    The symptom is asymmetric and misleading in both. Measured on the Bridge
    against 1.5.14: the first ``watch.library.search`` in a fresh Core did not
    answer in fifteen minutes; a second search issued afterwards, in the same
    process, answered in 51 seconds, and a third in 1.2. Everything that does
    not embed stayed instant throughout, so the engine looked healthy and the
    one tool an agent reaches for to find a source hung forever.

    When ``preload_weights`` is False, native C extensions are imported on the
    calling thread to prevent worker deadlocks, while ONNX model weights load
    lazily on first search/index call so idle servers stay small in RAM.

    Best-effort by design: :func:`warm_up` degrades to keyword-only search on a
    box where fastembed is missing or unloadable, and serving must start either
    way.
    """
    prev_preload = getattr(_warmup_state, "preload_weights", True)
    _warmup_state.preload_weights = preload_weights
    try:
        from watch_skill.index.db import connect, get_meta  # noqa: PLC0415

        warm_up()
        # Retrieval embeds with the model recorded in the index, not the
        # current default, so an index built by an older release pulls a
        # second model in -- lazily, on a worker thread, which is the exact
        # deadlock this function exists to prevent. Warm that one too.
        conn = connect()
        try:
            recorded = get_meta(conn, "embedding_model")
        finally:
            conn.close()
        if recorded and recorded != MODEL_NAME:
            warm_up(recorded)
    except Exception as exc:  # noqa: BLE001 - never block serving on a warmup
        print(f"[watch-skill] embedding warmup skipped ({exc})", file=sys.stderr)
    finally:
        _warmup_state.preload_weights = prev_preload


def warm_up(model_name: str | None = None) -> bool:
    """Load the embedding stack on the CALLING thread. Returns availability.

    Always imports native extensions (fastembed, numpy, onnxruntime, tokenizers)
    on the calling thread so worker threads never trigger the numpy
    ``create_module`` deadlock. Preloads ONNX model weights unless called inside
    ``warm_native_imports(preload_weights=False)``.
    """
    if not getattr(_warmup_state, "preload_weights", True):
        return _import_native_stack()
    return _get_model(model_name or MODEL_NAME) is not None


def embed_texts(texts: list[str], model_name: str | None = None) -> list[list[float]] | None:
    """Embed a batch of texts; ``None`` when embeddings are unavailable.

    ``model_name`` overrides the default — the index read/write paths pass
    the model recorded in the index meta so stored vectors and query vectors
    always come from the same model.
    """
    name = model_name or MODEL_NAME
    model = _get_model(name)
    if model is None or not texts:
        return None if model is None else []
    _tracker.begin_use(name)
    try:
        return [vec.tolist() for vec in model.embed(texts)]
    finally:
        _tracker.end_use(name)


def pack_vector(vector: list[float]) -> bytes:
    """float32 little-endian blob for SQLite storage.

    float16 was tried and measured, and rejected. It does halve the index —
    100k vectors go from 197 MB to 80 MB — and costs nothing in ranking
    (largest cosine error on this model's output: 2.3e-5, top-20 identical).
    But every read has to widen it back, and that dominates the scan: 115 ms
    becomes ~310 ms per 100k, the same whether the conversion is done in one
    astype, in cache-sized blocks, or by letting numpy handle a float16
    matmul. Trading 200 ms on every query for 118 MB of disk is the wrong way
    round for a search path.

    :func:`unpack_vector` still reads either width, so an index written
    during that experiment keeps working.
    """
    return struct.pack(f"<{len(vector)}f", *vector)


def unpack_vector(blob: bytes, dim: int) -> list[float]:
    """Decode a stored vector, float16 or the float32 an older index wrote.

    The width is inferred from the blob rather than recorded, so an index
    built before the switch keeps working without a migration and without a
    rewrite of every row.
    """
    if len(blob) == dim * 2:
        return list(struct.unpack(f"<{dim}e", blob))
    return list(struct.unpack(f"<{dim}f", blob))


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Cosine similarity without numpy (vectors are short; hot path is SQL)."""
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(y * y for y in b) ** 0.5
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def release_models() -> int:
    """Drop cached embedding models and return how many were released.

    Same reasoning as the OCR engine cache: shared deliberately at runtime,
    but inherited accidentally between tests.
    """
    global _unavailable
    with _tracker.lock:
        count = len(_models)
        _models.clear()
        _locally_cached.clear()
        _tracker.clear()
        _unavailable = False
    if count:
        gc.collect()
    return count


def release_models_if_idle(idle_seconds: float, now: float | None = None) -> int:
    """Release cached embedding models unused for at least ``idle_seconds``."""
    return _tracker.release_idle(_models, idle_seconds, now=now)
