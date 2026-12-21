"""
translator.py - wysyła rozpoznany tekst do serwera tłumaczeń i zwraca tłumaczenia.

Formaty (--server-format):

  argos (domyślny) - serwer Litestar + Argos Translate (app.py):
      POST /translate  {"language_from": "en", "language_to": "pl", "text": "Start game"}
      ->               {"language_from": "en", "language_to": "pl", "text": "Rozpocznij grę"}
      GET  /health     {"status": "ok", "languages": ["en", "pl"], "workers": 4}
      Jedna linia = jedno zapytanie; linie wysyłane są równolegle (serwer tłumaczy
      je w swojej puli wątków).

  simple:          POST {"texts": [...], "source": "en", "target": "pl"} -> {"translations": [...]}
  libretranslate:  POST {"q": [...], "source": "en", "target": "pl", "format": "text"}
                   -> {"translatedText": [...]}

Tłumaczenia są zapamiętywane (cache), więc ten sam tekst idzie do serwera tylko raz.
Używa wyłącznie biblioteki standardowej (urllib).
"""
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# kody języków Tesseract (eng, pol) -> kody Argos/ISO 639-1 (en, pl)
TESS_TO_ISO = {"eng": "en", "pol": "pl", "deu": "de", "fra": "fr", "spa": "es", "ita": "it",
               "por": "pt", "nld": "nl", "ces": "cs", "slk": "sk", "ukr": "uk", "rus": "ru",
               "jpn": "ja", "kor": "ko", "chi_sim": "zh", "chi_tra": "zt", "hun": "hu",
               "ron": "ro", "swe": "sv", "tur": "tr", "vie": "vi"}


def _normalize(text):
    return re.sub(r"\s+", " ", text).strip()


class ServerError(Exception):
    def __init__(self, msg, permanent=False):
        super().__init__(msg)
        self.permanent = permanent   # True = ponawianie nic nie da (np. brak modelu)


class Translator:
    def __init__(self, args):
        base = args.server.rstrip("/")
        self.base = base
        self.url = base + "/" + args.endpoint.lstrip("/")
        self.fmt = args.server_format
        self.source = args.source or self._source_from_ocr_lang(args.lang)
        self.target = args.target
        self.timeout = args.server_timeout
        self.api_key = args.api_key
        self.cache = {}
        self.down_until = 0.0
        host = urllib.parse.urlparse(self.url).hostname or ""
        # serwer lokalny: omijamy ewentualne proxy z HTTP_PROXY
        handlers = [urllib.request.ProxyHandler({})] \
            if host in ("127.0.0.1", "localhost", "::1", "0.0.0.0") else []
        self.opener = urllib.request.build_opener(*handlers)
        self.pool = ThreadPoolExecutor(max_workers=max(1, args.server_parallel),
                                       thread_name_prefix="translate-client")
        print(f"Tłumaczenie: {self.url} ({self.fmt}), {self.source} -> {self.target}")
        if self.fmt == "argos":
            self._check_health()

    @staticmethod
    def _source_from_ocr_lang(lang):
        first = lang.split("+")[0].strip()
        return TESS_TO_ISO.get(first, first)

    # -- HTTP ----------------------------------------------------------------
    def _post(self, payload):
        req = urllib.request.Request(
            self.url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode("utf-8")).get("error", "")
            except Exception:
                msg = ""
            # 400 = złe zapytanie, 422 = brak modelu dla pary języków -> nie ponawiać
            raise ServerError(f"HTTP {e.code}: {msg or e.reason}",
                              permanent=e.code in (400, 422))

    def _check_health(self):
        try:
            with self.opener.open(self.base + "/health", timeout=self.timeout) as resp:
                info = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            print(f"[tłumaczenie] UWAGA: serwer {self.base} nie odpowiada ({e}). "
                  f"Program działa dalej i będzie ponawiał próby.", file=sys.stderr)
            return
        langs = info.get("languages", [])
        print(f"Serwer OK: języki {langs}, wątków {info.get('workers')}")
        missing = [c for c in (self.source, self.target) if langs and c not in langs]
        if missing:
            print(f"[tłumaczenie] UWAGA: serwer nie ma modelu dla {missing}. Zainstaluj: "
                  f"python install_models.py {self.source} {self.target}", file=sys.stderr)

    # -- formaty ---------------------------------------------------------------
    def _translate_one_argos(self, text):
        data = self._post({"language_from": self.source, "language_to": self.target,
                           "text": text})
        if not isinstance(data, dict) or not isinstance(data.get("text"), str):
            raise ServerError(f"nieoczekiwana odpowiedź serwera: {str(data)[:200]}")
        return data["text"]

    def _translate_batch(self, texts):
        if self.fmt == "libretranslate":
            payload = {"q": texts, "source": self.source, "target": self.target,
                       "format": "text"}
            if self.api_key:
                payload["api_key"] = self.api_key
        else:
            payload = {"texts": texts, "source": self.source, "target": self.target}
        data = self._post(payload)
        if isinstance(data, dict):
            for key in ("translations", "translatedText", "translated", "result"):
                if key in data:
                    data = data[key]
                    break
        if isinstance(data, str) and len(texts) == 1:
            data = [data]
        if not isinstance(data, list) or len(data) != len(texts):
            raise ServerError(f"nieoczekiwana odpowiedź serwera: {str(data)[:200]}")
        return [str(x) for x in data]

    def _request(self, texts):
        if self.fmt == "argos":
            # równolegle, każda linia osobno; map zachowuje kolejność
            return list(self.pool.map(self._translate_one_argos, texts))
        return self._translate_batch(texts)

    # -- API dla get_view --------------------------------------------------------
    def translate(self, lines):
        """Uzupełnia ln.translation dla każdej linii (None = brak tłumaczenia)."""
        todo = sorted({_normalize(ln.text) for ln in lines} - set(self.cache))
        if todo and time.monotonic() >= self.down_until:
            try:
                for src, dst in zip(todo, self._request(todo)):
                    self.cache[src] = dst
                if len(self.cache) > 5000:          # prosty limit pamięci
                    self.cache = dict(list(self.cache.items())[-2500:])
            except ServerError as e:
                wait = 60.0 if e.permanent else 5.0
                print(f"[tłumaczenie] błąd serwera: {e} (ponowna próba za {wait:.0f} s)",
                      file=sys.stderr)
                self.down_until = time.monotonic() + wait
            except Exception as e:
                print(f"[tłumaczenie] serwer {self.url} niedostępny: {e} "
                      f"(ponowna próba za 5 s)", file=sys.stderr)
                self.down_until = time.monotonic() + 5.0
        for ln in lines:
            ln.translation = self.cache.get(_normalize(ln.text))
        return lines
