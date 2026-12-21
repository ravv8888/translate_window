"""Prosty serwer tłumaczenia maszynowego: Litestar + Granian (ASGI) + Argos Translate.

Uruchomienie:
    .venv/bin/granian --interface asgi --host 0.0.0.0 --port 8000 app:app

Równoległość:
    Każde tłumaczenie wykonuje się w osobnym wątku z dedykowanej puli
    (TRANSLATE_WORKERS, domyślnie liczba rdzeni / 2). CTranslate2 dostaje tyle
    samo "inter_threads", więc jeden załadowany model obsługuje tyle tłumaczeń
    naraz, ile jest wątków (bez tego wszystkie stałyby w jednej kolejce).

Izolacja klientów:
    - każde zapytanie ma własny słownik `data` i własny Future z puli,
      wynik wraca tylko do tego zapytania, które go zleciło;
    - omijamy współdzielony CachedTranslation z Argosa (globalny, niechroniony
      stan modyfikowany przy każdym tłumaczeniu) i wołamy bezpośrednio modele;
    - modele i sentencizery ładujemy raz przy starcie, a nie leniwie
      w wyścigu między wątkami.
"""
import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any

# Ustawienia CTranslate2 muszą trafić do środowiska PRZED importem argostranslate,
# bo settings.py czyta je w momencie importu.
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
    """Zwraca tłumaczenie bez współdzielonej warstwy CachedTranslation.

    Dla pivotu (X->en->Y) budujemy nowy, lokalny dla zapytania
    CompositeTranslation z "gołych" modeli.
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
    # Wykonywane w wątku z puli. Argos sam robi pivot przez "en",
    # jeśli nie ma bezpośredniej pary.
    translation = _get_translation(lang_from, lang_to)
    if translation is None:
        raise LookupError(f"{lang_from}->{lang_to}")
    return translation.translate(text)


def _installed_codes() -> set[str]:
    return {lang.code for lang in at.get_installed_languages()}


def _warmup() -> None:
    """Ładuje wszystkie modele i sentencizery raz, w jednym wątku."""
    for lang in at.get_installed_languages():
        for t in lang.translations_from:
            base = _uncached(t)
            if isinstance(base, at.PackageTranslation):
                base.translate("Warmup.")
    log.info("Modele załadowane, wątków tłumaczących: %d", WORKERS)


@post("/translate", status_code=200)
async def translate(request: Request) -> Response[dict[str, Any]]:
    # Body czytamy ręcznie, żeby zwracać własne komunikaty błędów
    # (zamiast domyślnej walidacji Litestara).
    try:
        data = await request.json()
    except Exception:
        return _error(400, "Niepoprawny JSON")
    if not isinstance(data, dict):
        return _error(400, "Niepoprawny JSON")

    missing = [f for f in REQUIRED_FIELDS if not isinstance(data.get(f), str)]
    if missing:
        return _error(400, f"Brak lub niepoprawny typ pól: {', '.join(missing)}")

    lang_from, lang_to = data["language_from"], data["language_to"]
    codes = _installed_codes()
    if lang_from not in codes or lang_to not in codes:
        return _error(
            422,
            f"Brak zainstalowanego modelu {lang_from}->{lang_to}. "
            f"Uruchom: .venv/bin/python install_models.py {lang_from} {lang_to}",
        )

    if lang_from != lang_to and data["text"]:
        # Każde tłumaczenie to osobne zadanie w puli wątków; await czeka
        # wyłącznie na Future tego zapytania, więc wyniki się nie mieszają.
        loop = asyncio.get_running_loop()
        try:
            data["text"] = await loop.run_in_executor(
                _executor, _translate, data["text"], lang_from, lang_to
            )
        except LookupError:
            return _error(422, f"Brak ścieżki tłumaczenia {lang_from}->{lang_to}")

    # Wszystkie pozostałe pola wracają bez zmian.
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
