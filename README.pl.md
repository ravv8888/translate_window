[English](README.md) | **Polski**

# get_view – tłumaczenie tekstu z ekranu gier i aplikacji na żywo

`get_view` uruchamia dowolny program, co 0,5 s przechwytuje obraz jego okna, rozpoznaje tekst (OCR), wysyła go do serwera tłumaczeń i rysuje tłumaczenie **w miejscu oryginalnego tekstu** na przezroczystej nakładce, przez którą przechodzą kliknięcia.

To prototyp funkcji tłumaczenia na żywo dla wieloplatformowego launchera gier.

```
okno programu ──► przechwytywanie ──► OCR ──► serwer tłumaczeń ──► nakładka nad oknem
                   (co 0,5 s)      (EasyOCR /  (HTTP, np. Argos     (tłumaczenie zakrywa
                                    Tesseract)  Translate)           oryginalny tekst)
```

## Możliwości

- **Dowolny program**: natywne aplikacje Windows, Linux i macOS oraz gry windowsowe na Linuksie/macOS przez **Wine / Proton** (pliki `.exe` są uruchamiane przez Wine automatycznie).
- **Wykrywanie systemu**: sposób przechwytywania jest wybierany na podstawie `sys.platform`:

  | System | Przechwytywanie okna | Nakładka |
  |---|---|---|
  | Windows | `PrintWindow` (zapasowo zrzut ekranu przez `mss`) | Qt, wyłączona ze zrzutów ekranu |
  | Linux X11 / XWayland | X11 (`python-xlib`), działa też dla gier pod Wine | Qt przez X11 |
  | Linux, czysty Wayland | `xdg-desktop-portal` ScreenCast + PipeWire (GStreamer) | Qt przez XWayland (tryb całego ekranu) |
  | macOS | Quartz `CGWindowListCreateImage` | Qt |

- **Dwa silniki OCR**: **EasyOCR** (sieć neuronowa, dużo lepsza na tekście z gier i filmów, obsługuje polski) i **Tesseract** (lekki i szybki, stworzony do dokumentów).
- **Filtrowanie fałszywych wykryć**: linia pojawia się dopiero wtedy, gdy jest w tym samym miejscu w kilku kolejnych klatkach (`--stable`). „Słowa” złożone z samych symboli są odrzucane.
- **Tłumaczenie w miejscu oryginału**: oryginalny tekst jest zakrywany kolorem tła pobranym z jego otoczenia, a tłumaczenie rysowane kontrastowym kolorem i czcionką dopasowaną do wielkości oryginału.
- **Pamięć tłumaczeń**: każdy tekst trafia do serwera tylko raz. Linie są wysyłane równolegle.
- **Odporność na awarie serwera**: gdy serwer nie działa, program działa dalej, pokazuje oryginalny tekst i ponawia próby.

## Pliki

| Plik | Przeznaczenie |
|---|---|
| `get_view.py` | główny program: uruchamianie, nakładka, pętla główna, opcje |
| `capture_backends.py` | przechwytywanie okna dla każdego systemu |
| `ocr_engines.py` | EasyOCR / Tesseract, łączenie słów w linie, filtr stabilności, ROI |
| `translator.py` | klient serwera tłumaczeń (tylko biblioteka standardowa) |
| `translate_server_example.py` | serwer-atrapa do testów (tylko biblioteka standardowa) |
| `requirements.txt` | zależności Pythona |

## Instalacja

Wymagany jest Python 3.10 lub nowszy.

### Linux (Ubuntu / Debian)

```bash
sudo apt install tesseract-ocr tesseract-ocr-pol libxcb-cursor0 \
                 python3-venv python3-gi gir1.2-gstreamer-1.0 \
                 gstreamer1.0-pipewire gstreamer1.0-plugins-base
# opcjonalnie, dla gier windowsowych:
sudo apt install wine

python3 -m venv --system-site-packages venv   # system-site-packages: PyGObject z apt
source venv/bin/activate
pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu   # PyTorch tylko na CPU, dla EasyOCR
pip install -r requirements.txt
```

`libxcb-cursor0` jest wymagany przez Qt 6 na X11. GStreamer i PyGObject są potrzebne tylko do przechwytywania na czystym Waylandzie (portal).

### Windows

1. Zainstaluj [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki) (w razie potrzeby zaznacz dodatkowe języki, np. polski).
2. Następnie:
   ```bat
   python -m venv venv
   venv\Scripts\activate
   pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
   pip install -r requirements.txt
   ```

### macOS

```bash
brew install tesseract tesseract-lang
python3 -m venv venv && source venv/bin/activate
pip install torch torchvision
pip install -r requirements.txt
```

Nadaj terminalowi uprawnienie **Nagrywanie ekranu** (Ustawienia systemowe → Prywatność i ochrona).

### Uwagi

- **EasyOCR jest opcjonalny.** Bez niego program używa Tesseract. Przy pierwszym uruchomieniu EasyOCR pobiera modele (ok. 100 MB).
- **Biblioteka Qt:** program używa PySide6, jeśli jest dostępny. Na wersjach Pythona, których PySide6 jeszcze nie obsługuje (np. 3.14), przechodzi na PyQt6. Zobacz [Licencje](#licencje).
- **OpenCV:** używaj `opencv-python-headless`. Zwykły `opencv-python` ma wbudowane własne Qt, które koliduje z PySide6/PyQt6.

## Serwer tłumaczeń

`get_view` komunikuje się z serwerem tłumaczeń przez HTTP, domyślnie `http://127.0.0.1:8000`. Obsługiwane są trzy formaty API (`--server-format`):

**`argos` (domyślny)**: jedno zapytanie na linię, wysyłane równolegle. Przy starcie program sprawdza `GET /health`:
```
POST /translate
{"language_from": "en", "language_to": "pl", "text": "Start game"}
→ {"language_from": "en", "language_to": "pl", "text": "Rozpocznij grę"}
```

**`simple`**: wiele linii naraz:
```
POST /translate
{"texts": ["Start game", "Options"], "source": "en", "target": "pl"}
→ {"translations": ["Rozpocznij grę", "Opcje"]}
```

**`libretranslate`**: zgodny z [LibreTranslate](https://libretranslate.com/) (`{"q": [...]}` → `{"translatedText": [...]}`).

Do szybkiego testu bez prawdziwego tłumacza uruchom serwer-atrapę (format `simple`). Zna kilka słów, a resztę oznacza jako `[pl] tekst`:
```bash
python translate_server_example.py
python get_view.py --server-format simple --lang eng --target pl vlc
```

## Użycie

```
python get_view.py [opcje get_view] program [argumenty programu...]
```

Opcje get_view podaje się **przed** programem. Wszystko po nazwie programu trafia do programu jako jego argumenty.

```bash
# gra windowsowa na Linuksie (przez Wine), angielski -> polski
python get_view.py --lang eng --target pl ~/Gry/gra/gra.exe

# visual novel / dialogi na dole ekranu: OCR tylko dolnych 35%
python get_view.py --lang eng --target pl --roi 0,0.65,1,0.35 ~/Gry/gra/gra.exe

# natywna aplikacja linuksowa z argumentami
python get_view.py --lang eng --target pl vlc ~/Wideo/film.mkv

# sam OCR: zielone ramki z rozpoznanym tekstem, bez serwera
python get_view.py --display ocr --lang pol+eng program.exe

# launcher, który uruchamia grę jako osobny proces (np. Steam): okno szukane po tytule
python get_view.py --title "Moja Gra" launcher.exe

# diagnostyka: nakładka zawsze widoczna i zapis każdej przechwyconej klatki
python get_view.py --always-show --save-dir klatki --lang eng program.exe
```

Program kończysz przez **Ctrl+C** w terminalu.

### Opcje

| Opcja | Domyślnie | Opis |
|---|---|---|
| `--interval` | `0.5` | odstęp między zrzutami w sekundach |
| `--lang` | `eng` | języki OCR w zapisie Tesseract, np. `eng`, `pol`, `pol+eng` |
| `--ocr` | `auto` | `auto` (EasyOCR, jeśli zainstalowany), `easyocr`, `tesseract` |
| `--min-conf` | 60 / 40 | minimalna pewność linii w % (Tesseract / EasyOCR) |
| `--stable` | `2` | w ilu kolejnych klatkach linia musi się powtórzyć, zanim się pokaże (więcej = mniej fałszywych wykryć, większe opóźnienie) |
| `--roi` | – | OCR tylko fragmentu okna: `x,y,szerokość,wysokość` jako ułamki 0–1 |
| `--psm` | `3` | tryb segmentacji Tesseract (`6` = jeden blok, `11` = rozproszone słowa) |
| `--ocr-max-side` | `1280` | EasyOCR: zmniejszaj klatki do tylu pikseli dłuższego boku (szybkość kontra drobny tekst) |
| `--display` | `translate` | `translate` = tłumaczenie w miejscu tekstu, `ocr` = ramki z rozpoznanym tekstem |
| `--server` | `http://127.0.0.1:8000` | adres serwera tłumaczeń |
| `--endpoint` | `/translate` | ścieżka API |
| `--server-format` | `argos` | `argos`, `simple`, `libretranslate` |
| `--source` | z `--lang` | język źródłowy wysyłany do serwera (np. `en`) |
| `--target` | `pl` | język docelowy |
| `--server-timeout` | `3` | limit czasu odpowiedzi serwera w sekundach |
| `--server-parallel` | `4` | ile linii tłumaczyć jednocześnie |
| `--api-key` | – | klucz API (LibreTranslate) |
| `--title` | – | wyrażenie regularne dla tytułu okna, zamiast szukania po procesach |
| `--wait` | `60` | ile sekund czekać na okno |
| `--always-show` | wył. | pokazuj nakładkę także wtedy, gdy program nie jest aktywnym oknem |
| `--kill-on-exit` | wył. | zamknij program przy wyjściu z get_view |
| `--save-dir` | – | zapisuj każdą przechwyconą klatkę jako PNG |
| `--wine` | `wine` / `$WINE` | polecenie Wine dla plików `.exe` na Linuksie/macOS |
| `--backend` | `auto` | Linux: `auto`, `x11`, `portal` |
| `--wayland-source` | `monitor` | portal: udostępnij `monitor` (nakładka działa) albo `window` (wyniki tylko w terminalu) |
| `--native-wayland` | wył. | nie wymuszaj XWayland dla natywnych aplikacji linuksowych |
| `--x11-wait` | `10` | Wayland: ile sekund szukać okna XWayland przed użyciem portalu |
| `--x11-redirect` | wył. | X11 **bez** kompozytora: wymuś przekierowanie XComposite (nie używać na XWayland) |
| `--capture` | `auto` | Windows: `auto`, `printwindow`, `screen` |
| `--tesseract` | – | ścieżka do programu `tesseract` |

## Budowanie pliku wykonywalnego

```bash
pyinstaller --onefile --name get_view get_view.py
```

Tesseract, modele EasyOCR i serwer tłumaczeń nie są dołączane do pliku i trzeba je zainstalować osobno.

## Znane ograniczenia

- **Gry w trybie wyłącznego pełnego ekranu** mogą nie pokazywać nakładki i dawać czarne zrzuty. Używaj trybu okna albo okna bez ramki (borderless).
- **Oprogramowanie anti-cheat** może blokować przechwytywanie okna.
- **Aplikacje działające tylko na Waylandzie** da się przechwycić wyłącznie przez portal. Nakładka działa wtedy tylko w trybie całego ekranu (`monitor`), a tłumaczenie może migać, bo nakładka trafia do przechwytywanego obrazu.
- **Skalowanie ułamkowe ekranu** (np. 125%) może lekko przesuwać nakładkę.
- **Obciążenie procesora:** EasyOCR na CPU jest wymagający. Pomaga `--roi`, większy `--interval` albo PyTorch z obsługą GPU.
- **macOS:** `CGWindowListCreateImage` jest oznaczone jako przestarzałe w nowych wersjach macOS. W przyszłości trzeba będzie przejść na ScreenCaptureKit.

## Licencje

Kod projektu jest udostępniony na licencji z pliku [`LICENSE`](LICENSE).

Zależności nie są dołączone do repozytorium. Użytkownik instaluje je sam i zachowują one własne licencje:

| Komponent | Licencja |
|---|---|
| OpenCV, Tesseract, pytesseract, EasyOCR | Apache 2.0 |
| NumPy, psutil, PyTorch | BSD |
| mss, PyObjC | MIT |
| pywin32 | PSF |
| PySide6, python-xlib, PyGObject, GStreamer | LGPL |
| **PyQt6** | **GPL v3** (lub komercyjna) |
| PyInstaller | GPL z wyjątkiem pozwalającym rozpowszechniać zbudowane pliki wykonywalne na dowolnej licencji |

**Uwaga dotycząca PyQt6:** program używa PyQt6 tylko wtedy, gdy nie ma PySide6. Jeśli rozpowszechniasz program razem z PyQt6, obowiązuje licencja GPL v3. Aby użyć licencji liberalnej albo zamkniętej, korzystaj z PySide6 (LGPL).

Modele tłumaczeń (np. pakiety Argos Translate) mają własne licencje. Sprawdź je przed rozpowszechnianiem.
