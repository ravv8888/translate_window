"""
translator.py - sends recognized text to a translation server and returns the translations.

Formats (--server-format):

argos (default) - Litestar server + Argos Translate (app.py):
POST /translate  {"language_from": "en", "language_to": "pl", "text": "Start game"}
->               {"language_from": "en", "language_to": "pl", "text": "Rozpocznij grę"}
GET  /health     {"status": "ok", "languages": ["en", "pl"], "workers": 4}
One line = one request; lines are sent in parallel (the server translates
them using its own thread pool). 

simple:          POST {"texts": [...], "source": "en", "target": "pl"} -> {"translations": [...]}
libretranslate:  POST {"q": [...], "source": "en", "target": "pl", "format": "text"}
-> {"translatedText": [...]}

Translations are cached, so any given piece of text is sent to the server only once.
Uses only the standard library (urllib).
"""
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# Tesseract language codes (eng, pol) -> Argos/ISO 639-1 codes (en, pl)
TESS_TO_ISO = {"eng": "en", "pol": "pl", "deu": "de", "fra": "fr", "spa": "es", "ita": "it",
               "por": "pt", "nld": "nl", "ces": "cs", "slk": "sk", "ukr": "uk", "rus": "ru",
               "jpn": "ja", "kor": "ko", "chi_sim": "zh", "chi_tra": "zt", "hun": "hu",
               "ron": "ro", "swe": "sv", "tur": "tr", "vie": "vi"}


def _normalize(text):
    return re.sub(r"\s+", " ", text).strip()


class ServerError(Exception):
    def __init__(self, msg, permanent=False):
        super().__init__(msg)
        self.permanent = permanent   # True = retrying will not help (e.g., missing model)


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
        # local server: bypass any potential proxy via HTTP_PROXY
        handlers = [urllib.request.ProxyHandler({})] \
            if host in ("127.0.0.1", "localhost", "::1", "0.0.0.0") else []
        self.opener = urllib.request.build_opener(*handlers)
        self.pool = ThreadPoolExecutor(max_workers=max(1, args.server_parallel),
                                       thread_name_prefix="translate-client")
        print(f"Translate: {self.url} ({self.fmt}), {self.source} -> {self.target}")
        if self.fmt == "argos":
            self._check_health()

    @staticmethod
    def _source_from_ocr_lang(lang):
        first = lang.split("+")[0].strip()
        return TESS_TO_ISO.get(first, first)

    """ ---------------------------- HTTP ---------------------------------------"""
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
            # 400 = bad request, 422 = no model available for the language pair -> do not retry
            raise ServerError(f"HTTP {e.code}: {msg or e.reason}",
                              permanent=e.code in (400, 422))

    def _check_health(self):
        try:
            with self.opener.open(self.base + "/health", timeout=self.timeout) as resp:
                info = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            print(f"[translation] NOTE: server {self.base} does not respond ({e}). "
                  f"The program continues to run and will keep retrying.", file=sys.stderr)
            return
        langs = info.get("languages", [])
        print(f"Serwer OK: laungage {langs}, wątków {info.get('workers')}")
        missing = [c for c in (self.source, self.target) if langs and c not in langs]
        if missing:
            print(f"[translation] NOTE: the server does not have a model for {missing}. Install: "
                  f"python install_models.py {self.source} {self.target}", file=sys.stderr)

    # -- formaty ---------------------------------------------------------------
    def _translate_one_argos(self, text):
        data = self._post({"language_from": self.source, "language_to": self.target,
                           "text": text})
        if not isinstance(data, dict) or not isinstance(data.get("text"), str):
            raise ServerError(f"unexpected server response: {str(data)[:200]}")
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
            raise ServerError(f"unexpected server response: {str(data)[:200]}")
        return [str(x) for x in data]

    def _request(self, texts):
        if self.fmt == "argos":
            # in parallel, each line separately; map preserves the order
            return list(self.pool.map(self._translate_one_argos, texts))
        return self._translate_batch(texts)

    """ ------------------------ API for get_view ---------------------------- """
    def translate(self, lines):
        """Populates ln.translation for each line (None = no translation)."""
        todo = sorted({_normalize(ln.text) for ln in lines} - set(self.cache))
        if todo and time.monotonic() >= self.down_until:
            try:
                for src, dst in zip(todo, self._request(todo)):
                    self.cache[src] = dst
                if len(self.cache) > 5000:          # simple memory limit
                    self.cache = dict(list(self.cache.items())[-2500:])
            except ServerError as e:
                wait = 60.0 if e.permanent else 5.0
                print(f"[translation] server error: {e} (try again in {wait:.0f} s)",
                      file=sys.stderr)
                self.down_until = time.monotonic() + wait
            except Exception as e:
                print(f"[translation] server {self.url} inaccessible: {e} "
                      f"(retry in 5 s)", file=sys.stderr)
                self.down_until = time.monotonic() + 5.0
        for ln in lines:
            ln.translation = self.cache.get(_normalize(ln.text))
        return lines
