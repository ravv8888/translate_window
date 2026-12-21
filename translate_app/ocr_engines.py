"""
ocr_engines.py - rozpoznawanie tekstu na klatkach z okna.

Silniki:
    easyocr    - sieć neuronowa (detekcja CRAFT + rozpoznawanie CRNN). Dużo lepsza
                 na tekście w grach/filmach (napisy, tekst na zdjęciach, kolorowe tła).
                 Wolniejsza na CPU, wymaga PyTorch.
    tesseract  - klasyczny OCR do dokumentów. Szybki i lekki, ale na klatkach wideo
                 często widzi "tekst" w teksturach i gubi słowa.

Dodatkowo:
    StabilityFilter - pokazuje linię dopiero, gdy pojawi się w N kolejnych klatkach
                      w tym samym miejscu (usuwa migające fałszywe wykrycia).
    roi             - OCR tylko na fragmencie okna (np. dolne 30% = napisy).
"""
import difflib
import os
import shutil
import sys
from dataclasses import dataclass

import cv2


@dataclass
class TextLine:
    x: int
    y: int
    w: int
    h: int
    text: str
    conf: float
    translation: object = None        # tekst z serwera (None = brak)
    bg: tuple = (0, 0, 0)             # kolor tła pod tekstem (BGR), do zakrycia oryginału
    fg: tuple = (255, 255, 255)       # kontrastowy kolor tłumaczenia (BGR)


# kody języków: Tesseract (pol, eng) -> EasyOCR (pl, en)
TESS_TO_EASY = {"pol": "pl", "eng": "en", "deu": "de", "fra": "fr", "spa": "es", "ita": "it",
                "por": "pt", "nld": "nl", "ces": "cs", "slk": "sk", "ukr": "uk", "rus": "ru",
                "jpn": "ja", "kor": "ko", "chi_sim": "ch_sim", "chi_tra": "ch_tra",
                "hun": "hu", "ron": "ro", "swe": "sv", "tur": "tr", "vie": "vi"}


def plausible_word(txt, conf, h):
    """Odsiewa typowy szum: same symbole, pojedyncze znaki, mikroskopijne wykrycia."""
    alnum = sum(ch.isalnum() for ch in txt)
    if alnum == 0 or alnum / len(txt) < 0.5:
        return False
    if alnum == 1 and conf < 85:
        return False
    if h < 6:
        return False
    return True


def group_words(words, min_line_conf):
    """Skleja słowa w linie (podobna wysokość + mała przerwa). Pewność oceniana dla
    CAŁEJ linii - dzięki temu jedno słabiej rozpoznane słowo nie wypada ze zdania."""
    words = sorted(words, key=lambda wd: wd.x)
    groups = []
    for wd in words:
        cy = wd.y + wd.h / 2
        for g in groups:
            last = g[-1]
            hh = max(last.h, wd.h)
            gap = wd.x - (last.x + last.w)
            if abs(cy - (last.y + last.h / 2)) < 0.5 * hh and -0.3 * hh <= gap < 1.5 * hh:
                g.append(wd)
                break
        else:
            groups.append([wd])

    lines = []
    for g in groups:
        if sum(ch.isalnum() for w in g for ch in w.text) < 2:
            continue
        # średnia ważona długością słów
        n = sum(len(w.text) for w in g)
        conf = sum(w.conf * len(w.text) for w in g) / n
        if conf < min_line_conf:
            continue
        x0, y0 = min(w.x for w in g), min(w.y for w in g)
        x1, y1 = max(w.x + w.w for w in g), max(w.y + w.h for w in g)
        lines.append(TextLine(x0, y0, x1 - x0, y1 - y0, " ".join(w.text for w in g), conf))
    lines.sort(key=lambda ln: (ln.y, ln.x))
    return lines


# --------------------------------------------------------------------------
# Tesseract
# --------------------------------------------------------------------------
class TesseractEngine:
    name = "tesseract"
    default_min_conf = 60.0

    def __init__(self, args):
        import pytesseract
        self.pt = pytesseract
        self._configure_path(args.tesseract)
        try:
            ver = pytesseract.get_tesseract_version()
        except pytesseract.TesseractNotFoundError:
            raise RuntimeError("nie znaleziono programu tesseract "
                               "(Ubuntu: sudo apt install tesseract-ocr tesseract-ocr-pol)")
        self.lang = args.lang
        self.psm = args.psm if args.psm is not None else 3
        self.min_conf = args.min_conf if args.min_conf is not None else self.default_min_conf
        print(f"OCR: Tesseract {ver}, języki {self.lang}, psm {self.psm}")

    def _configure_path(self, path):
        if path:
            self.pt.pytesseract.tesseract_cmd = path
            return
        if shutil.which("tesseract"):
            return
        for cand in (r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                     r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
                     os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
                     "/opt/homebrew/bin/tesseract", "/usr/local/bin/tesseract"):
            if os.path.isfile(cand):
                self.pt.pytesseract.tesseract_cmd = cand
                return

    def read(self, img):
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        scale = 2.0 if gray.shape[0] < 1200 else 1.0      # Tesseract lubi litery ~20-30 px
        if scale != 1.0:
            gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        gray = cv2.bilateralFilter(gray, 5, 50, 50)
        data = self.pt.image_to_data(gray, lang=self.lang, config=f"--psm {self.psm}",
                                     output_type=self.pt.Output.DICT)
        words = []
        for i, txt in enumerate(data["text"]):
            txt = (txt or "").strip()
            try:
                conf = float(data["conf"][i])
            except (TypeError, ValueError):
                conf = -1.0
            # słowa przyjmujemy luźno, próg pewności jest dla całej linii
            if not txt or conf < 30 or not plausible_word(txt, conf, data["height"][i] / scale):
                continue
            words.append(TextLine(int(data["left"][i] / scale), int(data["top"][i] / scale),
                                  int(data["width"][i] / scale), int(data["height"][i] / scale),
                                  txt, conf))
        return group_words(words, self.min_conf)


# --------------------------------------------------------------------------
# EasyOCR
# --------------------------------------------------------------------------
class EasyOcrEngine:
    name = "easyocr"
    default_min_conf = 40.0      # EasyOCR liczy pewność inaczej niż Tesseract

    def __init__(self, args):
        import easyocr
        langs = []
        for code in args.lang.split("+"):
            code = code.strip()
            langs.append(TESS_TO_EASY.get(code, code))
        try:
            import torch
            gpu = torch.cuda.is_available()
        except Exception:
            gpu = False
        print(f"OCR: EasyOCR, języki {langs}, {'GPU' if gpu else 'CPU'} "
              f"(pierwsze uruchomienie pobiera modele ~100 MB)")
        self.reader = easyocr.Reader(langs, gpu=gpu, verbose=False)
        self.min_conf = args.min_conf if args.min_conf is not None else self.default_min_conf
        self.max_side = args.ocr_max_side

    def read(self, img):
        h, w = img.shape[:2]
        scale = min(1.0, self.max_side / max(w, h))       # mniejszy obraz = szybciej na CPU
        small = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA) \
            if scale < 1.0 else img
        results = self.reader.readtext(small, detail=1, paragraph=False,
                                       canvas_size=self.max_side, mag_ratio=1.0)
        words = []
        for pts, text, conf in results:
            text = (text or "").strip()
            conf = float(conf) * 100.0
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            x0, y0 = min(xs) / scale, min(ys) / scale
            x1, y1 = max(xs) / scale, max(ys) / scale
            if not text or not plausible_word(text, conf + 40, y1 - y0):
                continue
            words.append(TextLine(int(x0), int(y0), int(x1 - x0), int(y1 - y0), text, conf))
        return group_words(words, self.min_conf)


# --------------------------------------------------------------------------
# Wybór silnika, ROI, filtr stabilności
# --------------------------------------------------------------------------
def make_engine(args):
    if args.ocr in ("auto", "easyocr"):
        try:
            return EasyOcrEngine(args)
        except ImportError:
            if args.ocr == "easyocr":
                raise RuntimeError("brak pakietu easyocr (pip install easyocr)")
            print("OCR: easyocr nie jest zainstalowany - używam Tesseract "
                  "(lepsze wyniki: pip install easyocr)", file=sys.stderr)
    return TesseractEngine(args)


def parse_roi(text):
    """'0,0.7,1,0.3' -> (x, y, w, h) jako ułamki szerokości/wysokości okna."""
    if not text:
        return None
    parts = [float(v) for v in text.split(",")]
    if len(parts) != 4 or not all(0.0 <= v <= 1.0 for v in parts):
        raise ValueError("--roi wymaga 4 liczb 0..1: x,y,szerokość,wysokość")
    return tuple(parts)


def read_with_roi(engine, img, roi):
    if roi is None:
        return engine.read(img)
    H, W = img.shape[:2]
    x, y = int(roi[0] * W), int(roi[1] * H)
    w, h = max(1, int(roi[2] * W)), max(1, int(roi[3] * H))
    lines = engine.read(img[y:y + h, x:x + w])
    for ln in lines:
        ln.x += x
        ln.y += y
    return lines


def _iou(a, b):
    ix = max(0, min(a.x + a.w, b.x + b.w) - max(a.x, b.x))
    iy = max(0, min(a.y + a.h, b.y + b.h) - max(a.y, b.y))
    inter = ix * iy
    union = a.w * a.h + b.w * b.h - inter
    return inter / union if union else 0.0


def _similar(a, b):
    return _iou(a, b) > 0.3 and \
        difflib.SequenceMatcher(None, a.text.lower(), b.text.lower()).ratio() > 0.6


class StabilityFilter:
    """Linia przechodzi, jeśli w podobnym miejscu i z podobną treścią była też
    w poprzednich (n-1) wynikach. Prawdziwy tekst trwa, szum miga."""

    def __init__(self, n):
        self.n = max(1, n)
        self.history = []

    def __call__(self, lines):
        if self.n == 1:
            return lines
        self.history.append(lines)
        self.history = self.history[-self.n:]
        if len(self.history) < self.n:
            return []
        return [ln for ln in lines
                if all(any(_similar(ln, o) for o in prev) for prev in self.history[:-1])]
