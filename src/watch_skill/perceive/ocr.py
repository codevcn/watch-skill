"""OCR on kept frames via RapidOCR (ONNX Runtime) — no system Tesseract needed.

RapidOCR ships per-script recognition models and downloads the right one on
first use into ``<data_dir>/models/ocr/`` (managed like our binaries, so the
doctor can see them). ``ocr_lang="auto"`` picks the model from the video's
detected language, so an Arabic video gets Arabic OCR without any flag.

The default PP-OCRv6 ``multi`` recognizer covers Latin scripts (accents
included), Chinese, and Japanese. Scripts it cannot read route to a
dedicated model; the (ocr_version, det) combos below were picked by a
rendered-ground-truth benchmark on real images — see docs/DECISIONS.md.
"""
from __future__ import annotations

import gc
import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from watch_skill.config import get_settings
from watch_skill.errors import PerceptionError, WatchSkillError
from watch_skill.models.lifecycle import CacheIdleTracker
from watch_skill.perceive.types import OcrBlock

_engines: dict[str, object] = {}
_tracker = CacheIdleTracker()

# ISO 639-1 code → script model key. Languages sharing a script map to the
# same model. Everything absent (en, zh, ja, es, fr, de, …) reads correctly
# with the bundled default multilingual recognizer.
_LANG_TO_SCRIPT: dict[str, str] = {
    "ar": "arabic", "fa": "arabic", "ur": "arabic", "ug": "arabic", "ku": "arabic",
    "ru": "eslav", "uk": "eslav", "be": "eslav",
    "bg": "cyrillic", "sr": "cyrillic", "mk": "cyrillic",
    "kk": "cyrillic", "ky": "cyrillic", "tg": "cyrillic", "mn": "cyrillic",
    "hi": "devanagari", "mr": "devanagari", "ne": "devanagari", "sa": "devanagari",
    "ko": "korean", "th": "th", "el": "el", "ta": "ta", "te": "te", "ka": "ka",
}


def resolve_ocr_lang(lang: str | None) -> str:
    """Map a requested/detected language onto an available OCR engine key."""
    if not lang:
        return "default"
    key = lang.split("-")[0].lower()
    return _LANG_TO_SCRIPT.get(key, "default")


def _script_params(script: str) -> dict:
    """RapidOCR params for one script model (benchmarked combos)."""
    from rapidocr.utils.typings import (  # noqa: PLC0415
        LangDet,
        LangRec,
        ModelType,
        OCRVersion,
    )

    # Arabic: the v5 recognizer returns visually-ordered (reversed) text;
    # v4 + the multilingual detector read 100% of the benchmark chars.
    # Korean: the default detector missed half the line; multi det fixed it.
    multi_det = {
        "Det.lang_type": LangDet.MULTI,
        "Det.ocr_version": OCRVersion.PPOCRV4,
        "Det.model_type": ModelType.MOBILE,
    }
    v4 = {"Rec.ocr_version": OCRVersion.PPOCRV4, "Rec.model_type": ModelType.MOBILE}
    v5 = {"Rec.ocr_version": OCRVersion.PPOCRV5, "Rec.model_type": ModelType.MOBILE}
    table: dict[str, dict] = {
        "arabic": {"Rec.lang_type": LangRec.ARABIC, **v4, **multi_det},
        "eslav": {"Rec.lang_type": LangRec.ESLAV, **v5},
        "cyrillic": {"Rec.lang_type": LangRec.CYRILLIC, **v5},
        "devanagari": {"Rec.lang_type": LangRec.DEVANAGARI, **v5},
        "korean": {"Rec.lang_type": LangRec.KOREAN, **v5, **multi_det},
        "th": {"Rec.lang_type": LangRec.TH, **v5},
        "el": {"Rec.lang_type": LangRec.EL, **v5},
        "ta": {"Rec.lang_type": LangRec.TA, **v5},
        "te": {"Rec.lang_type": LangRec.TE, **v5},
        "ka": {"Rec.lang_type": LangRec.KA, **v4},
    }
    return table[script]


_engine_lock = _tracker.lock


def _get_engine(lang: str = "default"):
    """Lazy per-language engine cache — models load once per process.

    The lock matters because the check and the construction are far apart in
    time: RapidOCR takes tens of seconds to build, so without it two live
    detector threads both miss the cache and both pay. Double-checked inside
    the lock so the fast path stays a dict lookup.
    """
    with _engine_lock:
        if lang in _engines:
            _tracker.touch(lang)
            return _engines[lang]
        engine = _build_engine(lang)
        _tracker.touch(lang)
        return engine


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ocr_assets_ready(models_dir: Path, params: dict[str, object]) -> bool:
    """True iff every ONNX file needed for this script config is present, non-empty, and SHA256-valid."""
    from rapidocr.inference_engine.base import FileInfo, InferSession
    from rapidocr.main import DEFAULT_CFG_PATH, ParseParams

    cfg = ParseParams.load(DEFAULT_CFG_PATH)
    cfg = ParseParams.update_batch(cfg, params)
    for enabled, sub in (
        (bool(cfg.Global.use_det), cfg.Det),
        (bool(cfg.Global.use_cls), cfg.Cls),
        (bool(cfg.Global.use_rec), cfg.Rec),
    ):
        if not enabled:
            continue
        explicit_path = getattr(sub, "model_path", None)
        if explicit_path is not None:
            ep = Path(explicit_path)
            if not (ep.is_file() and ep.stat().st_size > 0):
                return False
            continue
        info = InferSession.get_model_url(
            FileInfo(
                engine_type=sub.engine_type,
                ocr_version=sub.ocr_version,
                task_type=sub.task_type,
                lang_type=sub.lang_type,
                model_type=sub.model_type,
            )
        )
        expected_path = models_dir / Path(info["model_dir"]).name
        if not (expected_path.is_file() and expected_path.stat().st_size > 0):
            return False
        expected_sha = info.get("SHA256")
        if expected_sha and _file_sha256(expected_path) != str(expected_sha):
            return False
    return True


@contextmanager
def _offline_rapidocr_download_guard() -> Iterator[None]:
    from rapidocr.utils.download_file import DownloadFile

    from watch_skill.policy import Channel, get_policy, guard_egress

    if get_policy().check(Channel.SOURCE).allowed:
        yield
        return
    orig = DownloadFile._make_http_request

    @classmethod
    def _blocked_http_request(cls, url: str, logger):  # noqa: ARG001
        guard_egress(Channel.SOURCE)
        raise AssertionError(f"blocked RapidOCR download offline: {url}")

    DownloadFile._make_http_request = _blocked_http_request
    try:
        yield
    finally:
        DownloadFile._make_http_request = orig


def _build_engine(lang: str):
    try:
        from rapidocr import RapidOCR  # noqa: PLC0415
    except ImportError as exc:
        raise PerceptionError(
            "RapidOCR is not installed",
            code="perceive.missing_dependency",
            fix='install the OCR extra: `uv sync --extra ocr` or `pip install "watch-skill[ocr]"`',
        ) from exc
    models_dir = get_settings().data_dir / "models" / "ocr"
    params: dict[str, object] = {
        "Global.model_root_dir": str(models_dir),
        "Global.log_level": "warning",  # keep MCP stdio clean
        "Det.limit_type": "min",
        "Det.limit_side_len": 576,
    }
    if lang != "default":
        params.update(_script_params(lang))
    try:
        from watch_skill.health.storage import (  # noqa: PLC0415
            reserve_storage,
            rollback_new_children,
            safe_dir_bytes,
        )
        from watch_skill.policy import Channel, guard_egress  # noqa: PLC0415

        has_cached = _ocr_assets_ready(models_dir, params)
        if not has_cached:
            guard_egress(Channel.SOURCE)
        est_ocr_bytes = 0 if has_cached else 25 * 1024 * 1024
        before_entries = {p.name for p in models_dir.iterdir()} if models_dir.is_dir() else set()
        with (
            reserve_storage(
                estimated_bytes=est_ocr_bytes,
                purpose="ocr_model_download",
                tracked_paths=[models_dir],
            ) as ocr_lease,
            _offline_rapidocr_download_guard(),
        ):
            engine = RapidOCR(params=params)
            if not has_cached:
                try:
                    ocr_lease.renew(planned_total_bytes=safe_dir_bytes(models_dir))
                except WatchSkillError:
                    rollback_new_children(models_dir, before_entries)
                    raise
            _engines[lang] = engine
    except WatchSkillError:
        raise
    except Exception as exc:
        raise PerceptionError(
            f"could not initialize the {lang} OCR engine: {exc}",
            code="perceive.ocr_model_download_failed",
            fix=f"check network access (models auto-download to {models_dir}), "
            "or retry with ocr_lang=None for the bundled default model",
        ) from exc
    return _engines[lang]


def ocr_frame(
    image_path: Path, min_confidence: float = 0.5, lang: str | None = None
) -> list[OcrBlock]:
    """Extract text blocks from one frame. Empty list when nothing is legible.

    ``lang`` selects a script-specific recognition model when one is
    available (Arabic, Cyrillic, Devanagari, Korean, and more); anything
    else — including Latin scripts, Chinese, and Japanese — uses the bundled
    multilingual model. Scripts RapidOCR has no recognizer for (Lao, Khmer,
    Myanmar, Tibetan) route to the tesseract backend automatically; see
    ``ocr_backends.py`` for the registry and the ``ocr_backend`` setting.
    """
    from watch_skill.perceive.ocr_backends import (  # noqa: PLC0415
        ocr_frame_surya,
        ocr_frame_tesseract,
        resolve_backend,
    )

    backend = resolve_backend(lang)
    if backend == "tesseract":
        return ocr_frame_tesseract(image_path, lang or "en", min_confidence)
    if backend == "surya":
        return ocr_frame_surya(image_path, min_confidence)
    resolved_lang = resolve_ocr_lang(lang)
    engine = _get_engine(resolved_lang)
    _tracker.begin_use(resolved_lang)
    try:
        result = engine(str(image_path))
    finally:
        _tracker.end_use(resolved_lang)
    if result is None or not getattr(result, "txts", None):
        return []
    blocks: list[OcrBlock] = []
    for box, text, score in zip(result.boxes, result.txts, result.scores, strict=False):
        text = str(text)
        score = float(score)
        if score < min_confidence or not text.strip():
            continue
        xs = [float(point[0]) for point in box]
        ys = [float(point[1]) for point in box]
        blocks.append(
            OcrBlock(
                text=text.strip(),
                bbox=(min(xs), min(ys), max(xs), max(ys)),
                confidence=round(score, 3),
            )
        )
    return blocks


def release_engines() -> int:
    """Drop every cached OCR engine and return how many were released.

    Engines are cached process-globally because RapidOCR takes tens of seconds
    to build and a live session needs several detector threads to share one.
    That is right in production and wrong between tests: an engine built by one
    test stays resident for every test after it, holding ONNX weights that
    nothing in the resource governor can see — the browser admission cost is
    computed from the model registry, and these were never in it.
    """
    with _engine_lock:
        count = len(_engines)
        _engines.clear()
        _tracker.clear()
    if count:
        gc.collect()
    return count


def release_engines_if_idle(idle_seconds: float, now: float | None = None) -> int:
    """Release cached OCR engines unused for at least ``idle_seconds``."""
    return _tracker.release_idle(_engines, idle_seconds, now=now)
