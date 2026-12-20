# gem

Lightweight cross-platform Gemini Web CLI (~40 MB RAM) using browser cookies, with multi-browser cookie import, streaming markdown, model comparison, and a local tool-use agent loop.

## Features
- **Cross-platform:** Works on Linux, macOS, and Windows (`gem` / `gem.bat`).
- **Any browser cookie import:** Auto-detects or targets `chrome`, `edge`, `firefox`, `brave`, `chromium`, `vivaldi`, `opera`, `opera_gx`, `librewolf`, `safari`, or `arc`.
- **Fast daemon mode (Linux/macOS):** `gemd.py` keeps one warm HTTP/3 session in memory with automatic idle shutdown.
- **Models & comparison:** `-m auto|lite|flash|pro` (`helium`/`hydrogen`/`neon` aliases) and `--compare lite,flash,pro`.
- **Agent & raw modes:** Interactive REPL with `/paste`, `/copy`, `/diff`, `/compare`, `-f <file>` multimodal attachments, `-a` local tool loop, and `--raw` for clean script/pipe output.

## Installation

### Linux / macOS
```bash
git clone https://github.com/omarxd1000/gem.git
cd gem
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
chmod +x gem
```
Optionally symlink `./gem` into `~/.local/bin/gem`.

### Windows (PowerShell / CMD)
```powershell
git clone https://github.com/omarxd1000/gem.git
cd gem
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```
Run with `.\gem.bat` (or add the repo directory to your `PATH` to use `gem`).

## Authentication

Sign in to [gemini.google.com](https://gemini.google.com) in any supported browser, then import cookies:

```bash
# Auto-detect browser
gem --from-browser

# Or pick a specific browser
gem --from-browser chrome
gem --from-browser edge
gem --from-browser firefox
gem --from-browser brave

# Or paste cookies manually
gem --setup
```

> **Windows note:** Modern Chromium browsers (Chrome/Edge/Brave) may use App-Bound Encryption. If `--from-browser` cannot decrypt cookies while the browser is running, close the browser first, use Firefox, or run `gem --setup` to paste `__Secure-1PSID` and `__Secure-1PSIDTS` manually.

## Usage

```bash
# One-shot prompt
gem "explain B+ trees in 3 bullet points"

# Select model & raw output
gem --raw -m lite "summarize this"
gem -f notes.pdf "extract key points"

# Compare models side-by-side
gem --compare lite,flash,pro "compare quicksort and mergesort"

# Interactive REPL / agent mode
gem
gem -a --yolo "check tests and fix failing ones"
```
