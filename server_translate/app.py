"""
A simple machine translation server: Litestar + Granian (ASGI) + Argos Translate.

Execution:
.venv/bin/granian --interface asgi --host 0.0.0.0 --port 8000 app:app

Concurrency:
Each translation is performed in a separate thread from a dedicated pool
(TRANSLATE_WORKERS, defaulting to the number of CPU cores / 2). CTranslate2 is
configured with the same number of "inter_threads," allowing a single loaded
model to handle as many simultaneous translations as there are threads
(otherwise, all requests would be forced into a single queue).

Client isolation:
- Each request maintains its own `data` dictionary and a unique Future from the pool,
ensuring the result is returned exclusively to the requesting client;
- We bypass Argos's shared `CachedTranslation` (a global, unprotected state
modified during every translation) and invoke the models directly;
- Models and sentence segmenters are loaded once at startup, rather than
lazily—which would otherwise risk race conditions between threads.
"""
import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any

# CTranslate2 settings must be entered into the environment BEFORE argostranslate is imported,
# because settings.py reads them at the time of import.
_CPU = os.cpu_count() or 1
WORKERS = int(os.getenv("TRANSLATE_WORKERS", max(1, _CPU // 2)))
os.environ.setdefault("ARGOS_INTER_THREADS", str(WORKERS))
os.environ.setdefault("ARGOS_INTRA_THREADS", str(max(1, _CPU // WORKERS)))

import argostranslate.translate as at  # noqa: E402
from litestar import Litestar, Request, Response, get, post  # noqa: E402

log = logging.getLogger("translate")

REQUIRED_FIELDS = ("language_from", "language_to", "text")

_executor = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="translate")


def _error(status: int, message: str) -> Response[dict[str, str]]:
    return Response({"error": message}, status_code=status)


def _uncached(t: at.ITranslation) -> at.ITranslation:
    """Returns a translation without a shared Cache Translation layer. For a pivot (X->en->Y),
    we construct a new CompositeTranslation—local to the specific query—from the "raw" underlying models.
    """
    if isinstance(t, at.CachedTranslation):
        return _uncached(t.underlying)
    if isinstance(t, at.CompositeTranslation):
        return at.CompositeTranslation(_uncached(t.t1), _uncached(t.t2))
    return t


def _get_translation(lang_from: str, lang_to: str) -> at.ITranslation | None:
    src = at.get_language_from_code(lang_from)
    dst = at.get_language_from_code(lang_to)
    if src is None or dst is None:
        return None
    t = src.get_translation(dst)
    return _uncached(t) if t is not None else None


def _translate(text: str, lang_from: str, lang_to: str) -> str:
    # Executed in a thread from a pool. Argos performs the pivot itself via "en",
    # if there is no direct match.
    translation = _get_translation(lang_from, lang_to)
    if translation is None:
        raise LookupError(f"{lang_from}->{lang_to}")
    return translation.translate(text)


def _installed_codes() -> set[str]:
    return {lang.code for lang in at.get_installed_languages()}


def _warmup() -> None:
    """It loads all models and sentencizers once, in a single thread."""
    for lang in at.get_installed_languages():
        for t in lang.translations_from:
            base = _uncached(t)
            if isinstance(base, at.PackageTranslation):
                base.translate("Warmup.")
    log.info("Models loaded, translation threads: %d", WORKERS)


@post("/translate", status_code=200)
async def translate(request: Request) -> Response[dict[str, Any]]:
    # We read the body manually in order to return our own error messages.
    # (instead of Litestar’s default validation).
    try:
        data = await request.json()
    except Exception:
        return _error(400, "Invalid JSON")
    if not isinstance(data, dict):
        return _error(400, "Invalid JSON")

    missing = [f for f in REQUIRED_FIELDS if not isinstance(data.get(f), str)]
    if missing:
        return _error(400, f"Missing or incorrect field type: {', '.join(missing)}")

    lang_from, lang_to = data["language_from"], data["language_to"]
    codes = _installed_codes()
    if lang_from not in codes or lang_to not in codes:
        return _error(
            422,
            f"No model installed {lang_from}->{lang_to}. "
            f"Launch: .venv/bin/python install_models.py {lang_from} {lang_to}",
        )

    if lang_from != lang_to and data["text"]:
        # Each translation is a separate task in the thread pool; `await` waits.
        # exclusively to the Future of this query, so the results do not get mixed up.
        loop = asyncio.get_running_loop()
        try:
            data["text"] = await loop.run_in_executor(
                _executor, _translate, data["text"], lang_from, lang_to
            )
        except LookupError:
            return _error(422, f"No translation path available {lang_from}->{lang_to}")

    # All other fields remain unchanged.
    return Response(data)


@get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "languages": sorted(_installed_codes()),
        "workers": WORKERS,
    }


async def _on_startup() -> None:
    await asyncio.get_running_loop().run_in_executor(_executor, _warmup)


def _on_shutdown() -> None:
    _executor.shutdown(wait=False, cancel_futures=True)


app = Litestar(
    route_handlers=[translate, health],
    on_startup=[_on_startup],
    on_shutdown=[_on_shutdown],
)
