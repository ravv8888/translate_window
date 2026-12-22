
# get_view – live on-screen translation for games and apps

`get_view` launches any program, captures its window every 0.5 s, recognizes the text in it (OCR), sends the text to a translation server and draws the translation **in place of the original text** on a transparent, click-through overlay.

It is a prototype of the live-translation feature for a cross-platform game launcher.

```
program window ──► capture ──► OCR ──► translation server ──► overlay over the window
                (every 0.5 s)  (EasyOCR /   (HTTP, e.g. Argos     (translated text
                                Tesseract)   Translate)            covers the original)
```

## Features

- **Any program**: native Windows apps, Linux apps, macOS apps, and Windows games on Linux/macOS through **Wine / Proton** (`.exe` files are started through Wine automatically).
- **Platform detection**: the capture method is chosen from `sys.platform`:

  | System | Window capture | Overlay |
  |---|---|---|
  | Windows | `PrintWindow` (falls back to screen grab via `mss`) | Qt, excluded from screen capture |
  | Linux X11 / XWayland | X11 (`python-xlib`), works for Wine games too | Qt via X11 |
  | Linux, pure Wayland | `xdg-desktop-portal` ScreenCast + PipeWire (GStreamer) | Qt via XWayland (full-screen mode) |
  | macOS | Quartz `CGWindowListCreateImage` | Qt |

- **Two OCR engines**: **EasyOCR** (neural network, much better on game/video text, supports Polish) and **Tesseract** (light and fast, made for documents).
- **False-positive filtering**: a line is shown only after it appears in the same place in several consecutive frames (`--stable`); symbol-only "words" are discarded.
- **Translation in place**: the original text is covered with the background colour sampled around it, and the translation is drawn with a contrasting colour and a font size fitted to the original.
- **Translation cache**: each distinct text goes to the server only once. Lines are sent in parallel.
- **Robust to server outages**: if the server is down, the program keeps running, shows the original text and retries.

## Files

| File | Purpose |
|---|---|
| `get_view.py` | main program: launching, overlay, main loop, CLI |
| `capture_backends.py` | window capture per operating system |
| `ocr_engines.py` | EasyOCR / Tesseract, line grouping, stability filter, ROI |
| `translator.py` | client for the translation server (standard library only) |
| `translate_server_example.py` | dummy translation server for testing (standard library only) |
| `requirements.txt` | Python dependencies |

## Installation

Python 3.10 or newer is required.

### Linux (Ubuntu / Debian)

```bash
sudo apt install tesseract-ocr tesseract-ocr-pol libxcb-cursor0 \
                 python3-venv python3-gi gir1.2-gstreamer-1.0 \
                 gstreamer1.0-pipewire gstreamer1.0-plugins-base
# optional, for Windows games:
sudo apt install wine

python3 -m venv --system-site-packages venv   # system-site-packages: PyGObject from apt
source venv/bin/activate
pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu   # CPU-only PyTorch for EasyOCR
pip install -r requirements.txt
```

`libxcb-cursor0` is required by Qt 6 on X11. GStreamer and PyGObject are only needed for pure Wayland (portal) capture.

### Windows

1. Install [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki) (tick extra languages such as Polish if needed).
2. Then:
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

Grant the terminal **Screen Recording** permission (System Settings → Privacy & Security).

### Notes

- **EasyOCR is optional.** Without it the program uses Tesseract. EasyOCR downloads its models (~100 MB) on first use.
- **Qt binding:** PySide6 is used when available; on Python versions PySide6 does not support yet (e.g. 3.14) the program falls back to PyQt6. See [Licenses](#licenses).
- **OpenCV:** use `opencv-python-headless`. The regular `opencv-python` ships its own Qt and conflicts with PySide6/PyQt6.

## Translation server

`get_view` talks to an HTTP translation server, by default `http://127.0.0.1:8000`. Three API formats are supported (`--server-format`):

**`argos` (default)** – one request per line, sent in parallel; `GET /health` is checked at start-up:
```
POST /translate
{"language_from": "en", "language_to": "pl", "text": "Start game"}
→ {"language_from": "en", "language_to": "pl", "text": "Rozpocznij grę"}
```

**`simple`** – batch:
```
POST /translate
{"texts": ["Start game", "Options"], "source": "en", "target": "pl"}
→ {"translations": ["Rozpocznij grę", "Opcje"]}
```

**`libretranslate`** – compatible with [LibreTranslate](https://libretranslate.com/) (`{"q": [...]}` → `{"translatedText": [...]}`).

For a quick test without a real translator, run the dummy server (format `simple`). It knows a few words and marks everything else as `[pl] text`:
```bash
python translate_server_example.py
python get_view.py --server-format simple --lang eng --target pl vlc
```

## Usage

```
python get_view.py [get_view options] program [program arguments...]
```

get_view options go **before** the program; everything after the program name is passed to the program.

```bash
# Windows game, Linux (through Wine), English -> Polish
python get_view.py --lang eng --target pl ~/Games/game/game.exe

# visual novel / dialogue at the bottom of the screen: OCR only the bottom 35 %
python get_view.py --lang eng --target pl --roi 0,0.65,1,0.35 ~/Games/game/game.exe

# native Linux app with arguments
python get_view.py --lang eng --target pl vlc ~/Videos/film.mkv

# OCR only, green boxes with recognised text, no server
python get_view.py --display ocr --lang pol+eng program.exe

# launcher that starts the game as a separate process (e.g. Steam): find the window by title
python get_view.py --title "My Game" launcher.exe

# debugging: keep the overlay visible and save every captured frame
python get_view.py --always-show --save-dir frames --lang eng program.exe
```

Stop with **Ctrl+C** in the terminal.

### Options

| Option | Default | Description |
|---|---|---|
| `--interval` | `0.5` | seconds between captures |
| `--lang` | `eng` | OCR languages in Tesseract notation, e.g. `eng`, `pol`, `pol+eng` |
| `--ocr` | `auto` | `auto` (EasyOCR if installed), `easyocr`, `tesseract` |
| `--min-conf` | 60 / 40 | minimum line confidence in % (Tesseract / EasyOCR) |
| `--stable` | `2` | frames a line must persist before it is shown (higher = fewer false positives, more delay) |
| `--roi` | – | OCR only part of the window: `x,y,width,height` as fractions 0–1 |
| `--psm` | `3` | Tesseract page segmentation mode (`6` = single block, `11` = sparse words) |
| `--ocr-max-side` | `1280` | EasyOCR: downscale frames to this longer side (speed vs. small text) |
| `--display` | `translate` | `translate` = translation in place of the text, `ocr` = boxes with recognised text |
| `--server` | `http://127.0.0.1:8000` | translation server address |
| `--endpoint` | `/translate` | API path |
| `--server-format` | `argos` | `argos`, `simple`, `libretranslate` |
| `--source` | from `--lang` | source language sent to the server (e.g. `en`) |
| `--target` | `pl` | target language |
| `--server-timeout` | `3` | server response timeout in seconds |
| `--server-parallel` | `4` | lines translated at the same time |
| `--api-key` | – | API key (LibreTranslate) |
| `--title` | – | regex of the window title instead of the process tree |
| `--wait` | `60` | seconds to wait for the window |
| `--always-show` | off | show the overlay even when the program is not the active window |
| `--kill-on-exit` | off | close the program when get_view exits |
| `--save-dir` | – | save every captured frame as PNG |
| `--wine` | `wine` / `$WINE` | Wine command for `.exe` files on Linux/macOS |
| `--backend` | `auto` | Linux: `auto`, `x11`, `portal` |
| `--wayland-source` | `monitor` | portal: share a `monitor` (overlay works) or a `window` (terminal output only) |
| `--native-wayland` | off | do not force native Linux apps onto XWayland |
| `--x11-wait` | `10` | Wayland: seconds to look for an XWayland window before using the portal |
| `--x11-redirect` | off | X11 **without** a compositor: force XComposite redirection (do not use on XWayland) |
| `--capture` | `auto` | Windows: `auto`, `printwindow`, `screen` |
| `--tesseract` | – | path to the `tesseract` executable |

## Building an executable

```bash
pyinstaller --onefile --name get_view get_view.py
```

Tesseract, EasyOCR models and the translation server are not bundled and must be installed separately.

## Known limitations

- **Exclusive full-screen** games may not show the overlay and may produce black captures. Use windowed or borderless mode.
- **Anti-cheat** software may block window capture.
- **Pure Wayland** apps can only be captured through the portal; the overlay then works only in full-screen (`monitor`) mode, and the translation may flicker because the overlay is part of the captured image.
- **Fractional display scaling** (e.g. 125 %) can shift the overlay slightly.
- **CPU usage:** EasyOCR on CPU is heavy. Use `--roi`, a larger `--interval` or a GPU build of PyTorch.
- **macOS:** `CGWindowListCreateImage` is deprecated in recent macOS versions; ScreenCaptureKit will be needed in the future.

## Licenses

The project code is licensed under the license in the [`LICENSE`](LICENSE) file.

Dependencies are not included in this repository; they are installed by the user and keep their own licenses:

| Component | License |
|---|---|
| OpenCV, Tesseract, pytesseract, EasyOCR | Apache 2.0 |
| NumPy, psutil, PyTorch | BSD |
| mss, PyObjC | MIT |
| pywin32 | PSF |
| PySide6, python-xlib, PyGObject, GStreamer | LGPL |
| **PyQt6** | **GPL v3** (or commercial) |
| PyInstaller | GPL with an exception that allows distributing built executables under any license |

**Note on PyQt6:** the fallback to PyQt6 is used only when PySide6 is not installed. If you distribute the program together with PyQt6, the GPL v3 applies. To use a permissive or proprietary license, use PySide6 (LGPL).

Translation models (e.g. Argos Translate packages) have their own licenses. Check them before redistributing.
