"""Lightweight CLI wrapper around gemini_webapi."""

import argparse
import asyncio
import difflib
import importlib
import json
import logging
import os
from logging.handlers import RotatingFileHandler
import re
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

_IS_WIN = os.name == "nt"
if not _IS_WIN:
    import termios
    import tty
else:
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]


def _enable_windows_vt() -> None:
    """Enable ANSI/VT100 processing and UTF-8 output on Windows consoles."""
    if not _IS_WIN:
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _safe_chmod(path: Path, mode: int) -> None:
    """Apply POSIX file permissions on non-Windows platforms."""
    if not _IS_WIN:
        os.chmod(path, mode)

from gemini_webapi import AuthError, GeminiClient
from gemini_webapi.constants import Model
from gemini_webapi.exceptions import APIError

try:
    import gemini_webapi.utils.decorators as _gw_decorators

    _gw_decorators._DELAY_FACTOR = 2
except Exception:
    pass

from gem_sessions import (
    extract_at_files,
    get_session,
    list_agy_sessions,
    load_agy_context,
    load_context_rules,
    load_skills_index,
    load_sessions,
    upsert_session,
)

CONFIG_PATH = Path.home() / ".config" / "gemini-web" / "config.json"
HISTORY_PATH = Path.home() / ".cache" / "gemini-web" / "history"
DEBUG_LOG_PATH = Path.home() / ".cache" / "gemini-web" / "debug.log"
_dbg = logging.getLogger("gem")


def setup_debug_logging(verbose: bool = False) -> None:
    """Configure always-on rotating file debug logging and route gemini_webapi logs into it."""
    if _dbg.handlers:
        return
    _dbg.setLevel(logging.DEBUG)
    _dbg.propagate = False
    try:
        DEBUG_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            DEBUG_LOG_PATH, maxBytes=2_000_000, backupCount=2, encoding="utf-8"
        )
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)s [%(name)s] %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        _dbg.addHandler(fh)
    except OSError:
        return

    from loguru import logger

    if not verbose:
        logger.remove()
    logger.add(
        lambda m: _dbg.log(m.record["level"].no, f"[gemini_webapi] {m.record['message']}"),
        level="DEBUG",
        format="{message}",
    )
REPL_COMMANDS = [
    "/help",
    "/new",
    "/model",
    "/mode",
    "/plan",
    "/settings",
    "/theme",
    "/diff",
    "/context",
    "/usage",
    "/init",
    "/compact",
    "/sessions",
    "/resume",
    "/restart",
    "/agy-resume",
    "/file",
    "/cd",
    "/thoughts",
    "/expand",
    "/agent",
    "/yolo",
    "/copy",
    "/watch",
    "/clear",
    "/quit",
]
PERMISSION_MODES = ("ask", "accept-edits", "yolo")
DEFAULT_CONFIG = {
    "secure_1psid": "",
    "secure_1psidts": "",
    "cookies": [],
    "default_model": "unspecified",
    "model_aliases": {},
    "timeout": 60,
    "init_timeout": 15,
    "auto_refresh": True,
    "fast_init": True,
    "stream": True,
    "format_markdown": True,
    "typing_animation": True,
    "typing_delay_ms": 8,
    "agent_default": True,
    "agent_auto_approve": False,
    "permission_mode": "ask",
    "theme": "agy-dark",
    "model_display_names": {},
    "load_gemini_md": True,
    "load_global_gemini_md": True,
    "global_gemini_compact": True,
    "load_skills": True,
    "skills_compact": True,
    "context_max_chars": 12000,
    "show_thoughts_preview": True,
    "agent_max_steps": 0,
    "agent_check_interval": 80,
    "agent_auto_continue": 5,
    "agent_rollover_chars": 45000,
    "agent_max_rollovers": 4,
    "agent_tool_followup_model": "lite",
    "agent_cmd_timeout": 30,
    "agent_gui_detach_sec": 2.5,
    "agent_output_chars": 8000,
    "paste_collapse_chars": 100,
    "agent_require_verify": True,
    "agent_verify_max_nudges": 1,
    "agent_verify_skip_exts": [".md", ".txt", ".rst", ".log"],
    "media_dir": "",
    "compare_models": ["lite", "helium", "neon"],
    "http3": True,
    "daemon_enabled": True,
    "daemon_idle_timeout": 300,
    "session_cache_ttl": 900,
    "request_timeout": 120,
    "watchdog_timeout": 55,
}
AGENT_SYSTEM_PROMPT = (
    f"[CLI TOOL BRIDGE] Local terminal wrapper (`gem`) in: {{cwd}}\n"
    "Emit XML tool tags (they run locally; outputs return in <tool_result>):\n"
    f"1. <run>{'PowerShell command' if _IS_WIN else 'bash command'}</run>\n"
    "2. <read>file path</read>\n"
    '3. <write path="path">full content</write>\n'
    '4. <edit path="path"><old>exact</old><new>replacement</new></edit>\n'
    "5. <view>image/pdf path</view> (attach screenshot/media to inspect visually)\n"
    "Rules:\n"
    "- Prefer <edit> over <write>. Batch independent tags in one reply.\n"
    "- ALWAYS test what you create/edit via <run> before finishing (run it, check exit code & real output, test edge cases); on error, fix and re-test. For GUI/HTML/visual output, capture a screenshot (e.g. xfce4-screenshooter or brave-browser --headless --screenshot) and inspect it with <view>.\n"
    "- Answer normal questions directly with NO tags. Final reply: terse (1-4 lines), NO tags.\n"
    "- Subagents via <run>: `gem --raw -a --yolo -m <lite|helium|neon> \"...\"` (1 level max).\n"
    "- Launch GUI/long-running apps (wine, games, browsers, servers) detached: `setsid <cmd> >/dev/null 2>&1 </dev/null &`.\n"
    "{rules_block}{skills_block}\n"
    "User request:\n"
)
COOKIE_NAMES = {
    "__Secure-1PSID",
    "__Secure-1PSIDTS",
    "__Secure-1PSIDCC",
    "__Secure-3PSID",
    "__Secure-3PSIDTS",
    "__Secure-3PSIDCC",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "__Secure-OSID",
    "OSID",
    "SID",
    "HSID",
    "SSID",
    "APISID",
    "SAPISID",
    "SIDCC",
}
SHORT_ALIASES = {
    "auto": "auto",
    "pro": "e6fa609c3fa255c0",
    "thinking": "e6fa609c3fa255c0",
    "neon": "e6fa609c3fa255c0",
    "flash": "56fdd199312815e2",
    "helium": "56fdd199312815e2",
    "hydrogen": "56fdd199312815e2",
    "lite": "8c46e95b1a07cecc",
}


def load_config() -> dict:
    """Load config from ~/.config/gemini-web/config.json with defaults."""
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        with CONFIG_PATH.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            cfg.update(data)
    return cfg


def clear_cookie_cache() -> None:
    """Remove cached gemini_webapi cookie files so fresh cookies take effect."""
    try:
        mod = importlib.import_module("gemini_webapi.utils.rotate_1psidts")
        cache_dir = mod._get_cookie_cache_dir()
        for path in cache_dir.glob(".cached_cookies_*.json"):
            path.unlink(missing_ok=True)
    except Exception:
        pass


def _stop_daemon_quiet() -> None:
    """Stop running gemd so it reloads newly saved cookies on next call."""
    if _IS_WIN:
        return
    sock_path = Path.home() / ".cache" / "gemini-web" / "gemd.sock"
    if not sock_path.exists():
        return
    try:
        import socket

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            s.connect(str(sock_path))
            s.sendall(b'{"cmd":"stop"}\n')
    except Exception:
        pass


def save_config(cfg: dict) -> None:
    """Persist config atomically with 0600 permissions."""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    _safe_chmod(CONFIG_PATH.parent, 0o700)
    with CONFIG_PATH.open("w", encoding="utf-8") as fh:
        json.dump(cfg, fh, indent=2)
        fh.write("\n")
    _safe_chmod(CONFIG_PATH, 0o600)
    clear_cookie_cache()


def run_setup() -> int:
    """Interactively configure Gemini Web cookies."""
    print("Paste cookies from an Incognito window logged into gemini.google.com:")
    psid = input("__Secure-1PSID: ").strip().strip("'\"")
    psidts = input("__Secure-1PSIDTS (optional, press Enter if absent): ").strip().strip("'\"")
    if not psid:
        print("Error: __Secure-1PSID cannot be empty.", file=sys.stderr)
        return 1
    global _RAW_MODE
    _RAW_MODE = bool(args.raw or os.environ.get("GEM_RAW") == "1")

    cfg = load_config()
    cfg["secure_1psid"] = psid
    cfg["secure_1psidts"] = psidts
    cfg["cookies"] = []
    save_config(cfg)
    _stop_daemon_quiet()
    print(f"Saved cookies to {CONFIG_PATH} (chmod 600).")
    return 0


SUPPORTED_BROWSERS = (
    "brave",
    "chrome",
    "chromium",
    "edge",
    "firefox",
    "librewolf",
    "opera",
    "opera_gx",
    "vivaldi",
    "safari",
    "arc",
)

if _IS_WIN:
    _DEFAULT_BROWSER_ORDER = (
        "edge",
        "chrome",
        "brave",
        "firefox",
        "opera",
        "opera_gx",
        "vivaldi",
        "chromium",
        "librewolf",
    )
elif sys.platform == "darwin":
    _DEFAULT_BROWSER_ORDER = (
        "safari",
        "chrome",
        "brave",
        "firefox",
        "arc",
        "edge",
        "vivaldi",
        "opera",
        "chromium",
        "librewolf",
    )
else:
    _DEFAULT_BROWSER_ORDER = (
        "brave",
        "chrome",
        "chromium",
        "firefox",
        "edge",
        "vivaldi",
        "opera",
        "librewolf",
    )


def import_from_browser(browser: str = "auto", quiet: bool = False) -> int:
    """Extract Gemini Web cookies from any supported browser and save to config."""
    try:
        import browser_cookie3
    except ImportError:
        if not quiet:
            print("Error: browser-cookie3 is not installed. Run: pip install browser-cookie3", file=sys.stderr)
        return 1

    norm = (browser or "auto").strip().lower().replace("-", "_")
    if norm not in ("auto", "all") and norm not in SUPPORTED_BROWSERS:
        if not quiet:
            print(
                f"Unsupported browser '{browser}'. Supported: auto, {', '.join(SUPPORTED_BROWSERS)}",
                file=sys.stderr,
            )
        return 1

    cfg = load_config()
    if norm in ("auto", "all"):
        candidates: list[str] = []
        pref = str(cfg.get("cookie_browser") or "").strip().lower().replace("-", "_")
        if pref in SUPPORTED_BROWSERS:
            candidates.append(pref)
        for b in _DEFAULT_BROWSER_ORDER:
            if b not in candidates:
                candidates.append(b)
    else:
        candidates = [norm]

    preferred_domains = {".google.com", "gemini.google.com"}
    last_err = ""
    tried: list[str] = []

    for name in candidates:
        loader = getattr(browser_cookie3, name, None)
        if loader is None:
            continue
        tried.append(name)
        try:
            jar = loader(domain_name="google.com")
        except Exception as exc:
            last_err = f"{name}: {exc}"
            continue

        found_primary: dict[str, tuple[int, str]] = {}
        deduped: dict[tuple[str, str], dict[str, str]] = {}

        for cookie in jar:
            if cookie.name not in COOKIE_NAMES or cookie.is_expired() or not cookie.value:
                continue
            domain = cookie.domain or ".google.com"
            deduped[(cookie.name, domain)] = {
                "name": cookie.name,
                "value": cookie.value,
                "domain": domain,
            }
            if cookie.name in ("__Secure-1PSID", "__Secure-1PSIDTS"):
                priority = 2 if domain in preferred_domains else 1
                prev = found_primary.get(cookie.name)
                if prev is None or priority > prev[0]:
                    found_primary[cookie.name] = (priority, cookie.value)

        psid = found_primary.get("__Secure-1PSID", (0, ""))[1]
        psidts = found_primary.get("__Secure-1PSIDTS", (0, ""))[1]
        if psid:
            cookies = list(deduped.values())
            cfg["secure_1psid"] = psid
            cfg["secure_1psidts"] = psidts
            cfg["cookies"] = cookies
            cfg["cookie_browser"] = name
            save_config(cfg)
            _stop_daemon_quiet()
            if not quiet:
                print(f"Imported {len(cookies)} cookies from {name} into {CONFIG_PATH}.")
            return 0

    if not quiet:
        msg = (
            f"No active __Secure-1PSID cookie found (tried: {', '.join(tried) or norm}). "
            "Make sure you are signed in to gemini.google.com."
        )
        if last_err:
            msg += f" Last error: {last_err}"
        if _IS_WIN:
            msg += " On Windows, close the browser first or run `gem --setup` if App-Bound Encryption blocks decryption."
        print(msg, file=sys.stderr)
    return 1


def import_from_brave(quiet: bool = False) -> int:
    """Backward-compatible wrapper for importing Gemini Web cookies from Brave."""
    return import_from_browser("brave", quiet=quiet)


def merged_aliases(cfg: dict | None = None) -> dict[str, str]:
    """Return short model aliases merged with optional config overrides."""
    aliases = dict(SHORT_ALIASES)
    if cfg and isinstance(cfg.get("model_aliases"), dict):
        for k, v in cfg["model_aliases"].items():
            if k and v:
                aliases[str(k).strip().lower()] = str(v).strip()
    return aliases


def resolve_model_arg(raw: str | None, cfg: dict | None = None) -> str | None:
    """Normalize a model flag/config string to a gemini_webapi model name/id or None."""
    if not raw:
        return None
    cleaned = raw.strip()
    lower = cleaned.lower()
    if lower in ("", "unspecified", "default", "gemini default"):
        return None
    aliases = merged_aliases(cfg)
    if lower in aliases:
        return aliases[lower]
    for member in Model:
        if lower == member.name.lower() or lower == member.model_name.lower():
            return None if member.model_name == "unspecified" else member.model_name
    custom_names = cfg.get("model_display_names") if isinstance(cfg, dict) else None
    if isinstance(custom_names, dict):
        for k, disp in custom_names.items():
            if str(disp).strip().lower() == lower:
                return resolve_model_arg(str(k), cfg)
    for k, disp in MODEL_DISPLAY_NAMES.items():
        if disp.lower() == lower:
            return k
    return cleaned


def print_models(cfg: dict | None = None) -> None:
    """Print known Model enum entries and short aliases."""
    print("Known models:")
    for member in Model:
        print(f"  {member.model_name:<26} ({member.name})")
    print("\nShort aliases:")
    for alias, target in merged_aliases(cfg).items():
        print(f"  {alias:<26} -> {target}")


def validate_files(paths: list[str]) -> list[Path]:
    """Validate attachment file paths exist and are readable files."""
    resolved: list[Path] = []
    for raw in paths:
        p = Path(raw).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"Attachment not found: {raw}")
        resolved.append(p)
    return resolved


SESSION_CACHE_PATH = Path.home() / ".cache" / "gemini-web" / "session_cache.json"


def _psid_fingerprint(psid: str, psidts: str | None) -> str:
    import hashlib

    raw = f"{psid}|{psidts or ''}".encode("utf-8", errors="ignore")
    return hashlib.sha256(raw).hexdigest()


def _load_session_cache(psid: str, psidts: str | None, ttl: float) -> dict | None:
    if ttl <= 0 or not SESSION_CACHE_PATH.exists():
        return None
    try:
        data = json.loads(SESSION_CACHE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        if data.get("fp") != _psid_fingerprint(psid, psidts):
            return None
        if (time.time() - float(data.get("ts", 0))) > ttl:
            return None
        if not data.get("access_token") or not data.get("session_id") or not data.get("models"):
            return None
        return data
    except Exception:
        return None


def _save_session_cache(client: GeminiClient, psid: str, psidts: str | None) -> None:
    try:
        if not getattr(client, "access_token", None) or not getattr(client, "session_id", None):
            return
        SESSION_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        cookie_dict: dict[str, str] = {}
        try:
            for k, v in dict(client.cookies).items():
                if k and v:
                    cookie_dict[str(k)] = str(v)
        except Exception:
            pass
        models_dump: dict = {}
        try:
            for mk, mv in getattr(client, "_model_registry", {}).items():
                models_dump[str(mk)] = mv.model_dump(mode="json")
        except Exception:
            models_dump = {}
        if not models_dump:
            return
        payload = {
            "ts": time.time(),
            "fp": _psid_fingerprint(psid, psidts),
            "access_token": client.access_token,
            "build_label": getattr(client, "build_label", "") or "",
            "session_id": client.session_id,
            "language": getattr(client, "language", "en") or "en",
            "push_id": getattr(client, "push_id", "") or "",
            "cookies": cookie_dict,
            "models": models_dump,
        }
        SESSION_CACHE_PATH.write_text(json.dumps(payload), encoding="utf-8")
        _safe_chmod(SESSION_CACHE_PATH, 0o600)
    except Exception:
        pass


def invalidate_session_cache() -> None:
    try:
        SESSION_CACHE_PATH.unlink(missing_ok=True)
    except Exception:
        pass


async def create_client(
    cfg: dict,
    verbose: bool = False,
    auto_refresh: bool | None = None,
    _allow_brave_retry: bool = True,
    use_cache: bool = True,
) -> GeminiClient:
    """Create and initialize GeminiClient using saved cookies."""
    cookies = cfg.get("cookies") or []
    psid = str(cfg.get("secure_1psid") or "").strip()
    psidts = str(cfg.get("secure_1psidts") or "").strip() or None
    if not psid:
        for item in cookies:
            if item.get("name") == "__Secure-1PSID" and item.get("value"):
                psid = str(item["value"]).strip()
            elif item.get("name") == "__Secure-1PSIDTS" and item.get("value") and not psidts:
                psidts = str(item["value"]).strip()
    if not psid:
        print("No cookies configured. Run: gem --from-browser  (or: gem --setup)", file=sys.stderr)
        raise SystemExit(1)

    http_timeout = float(cfg.get("timeout", 60))
    client = GeminiClient(
        psid,
        psidts,
        timeout=http_timeout,
        watchdog_timeout=float(cfg.get("watchdog_timeout", 55)),
    )
    for item in cookies:
        name = item.get("name")
        value = item.get("value")
        domain = item.get("domain") or ".google.com"
        if name and value:
            client._cookies.set(name, value, domain=domain, secure=True)

    ttl = float(cfg.get("session_cache_ttl", 900))
    if use_cache and ttl > 0 and not verbose:
        cached = _load_session_cache(psid, psidts, ttl)
        if cached is not None:
            try:
                from curl_cffi.const import CurlFollow, CurlHttpVersion
                from curl_cffi.requests import AsyncSession
                from gemini_webapi.types.availablemodel import AvailableModel

                session = AsyncSession(
                    impersonate=client.impersonate,
                    proxy=client.proxy,
                    allow_redirects=CurlFollow.SAFE,
                    http_version=CurlHttpVersion.V3 if cfg.get("http3", True) else CurlHttpVersion.NONE,
                    verify=client.kwargs.get("verify", True),
                    timeout=http_timeout,
                )
                for ck, cv in (cached.get("cookies") or {}).items():
                    if ck and cv:
                        client._cookies.set(str(ck), str(cv), domain=".google.com", secure=True)
                session.cookies.update(client._cookies)
                client._model_registry = {
                    str(mk): AvailableModel.model_validate(mv)
                    for mk, mv in cached["models"].items()
                }
                client.client = session
                client.access_token = str(cached["access_token"])
                client.build_label = str(cached.get("build_label") or "")
                client.session_id = str(cached["session_id"])
                client.language = str(cached.get("language") or "en")
                client.push_id = str(cached.get("push_id") or "")
                client.timeout = http_timeout
                client.auto_close = False
                client.auto_refresh = False
                client._running = True
                client.last_activity_time = time.time()
                client._from_cache = True  # type: ignore[attr-defined]
                _dbg.debug(
                    "create_client: session cache hit (models=%d, ttl=%.0fs)",
                    len(client._model_registry),
                    ttl,
                )
                _install_stream_tool_flag(client, use_http3=bool(cfg.get("http3", True)))
                return client
            except Exception as exc:
                _dbg.debug("create_client: session cache load failed (%s)", exc)
                invalidate_session_cache()
        else:
            _dbg.debug("create_client: session cache miss")

    if cfg.get("fast_init", True):
        async def fast_init_rpc() -> None:
            await client._fetch_user_status()
            client.last_activity_time = time.time()

        client._init_rpc = fast_init_rpc

    refresh = bool(cfg.get("auto_refresh", True)) if auto_refresh is None else auto_refresh
    init_timeout = float(cfg.get("init_timeout", 15))
    t_init = time.monotonic()
    _dbg.debug("create_client: init start (fast_init=%s, timeout=%.0fs)", cfg.get("fast_init", True), init_timeout)
    try:
        await asyncio.wait_for(
            client.init(
                timeout=float(cfg.get("timeout", 60)),
                auto_refresh=refresh,
                verbose=verbose,
            ),
            timeout=init_timeout,
        )
    except asyncio.TimeoutError as exc:
        _dbg.error("create_client: init timed out after %.1fs", init_timeout)
        try:
            await client.close()
        except Exception:
            pass
        print(
            f"Initialization timed out after {init_timeout:g}s (cookies likely stale or rejected). "
            "Refresh cookies via: gem --from-browser  (or: gem --setup)",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc
    except AuthError as exc:
        _dbg.error("create_client: AuthError: %s", exc)
        try:
            await client.close()
        except Exception:
            pass
        print(
            f"Authentication failed ({exc}). Refresh cookies via: gem --from-browser  (or: gem --setup)",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc
    except Exception as exc:
        _dbg.exception("create_client: init failed: %s", exc)
        try:
            await client.close()
        except Exception:
            pass
        print(
            f"Failed to initialize Gemini client ({exc}). Try refreshing cookies via: gem --from-browser  (or: gem --setup)",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc

    acct_status = getattr(getattr(client, "account_status", None), "name", "")
    _dbg.debug(
        "create_client: init ok in %.2fs (status=%s, models=%d)",
        time.monotonic() - t_init,
        acct_status or "unknown",
        len(getattr(client, "_model_registry", {}) or {}),
    )
    if acct_status == "UNAUTHENTICATED":
        _dbg.warning("create_client: UNAUTHENTICATED (allow_brave_retry=%s)", _allow_brave_retry)
        invalidate_session_cache()
        if _allow_brave_retry and import_from_browser("auto", quiet=True) == 0:
            new_cfg = load_config()
            if (
                str(new_cfg.get("secure_1psid") or "").strip() != psid
                or str(new_cfg.get("secure_1psidts") or "").strip() != (psidts or "")
                or (new_cfg.get("cookies") or []) != cookies
            ):
                try:
                    await client.close()
                except Exception:
                    pass
                return await create_client(
                    new_cfg,
                    verbose=verbose,
                    auto_refresh=auto_refresh,
                    _allow_brave_retry=False,
                    use_cache=False,
                )
        print(
            "Warning: Gemini Web cookies expired (UNAUTHENTICATED). Run: gem --from-browser (or gem --setup).",
            file=sys.stderr,
        )
    else:
        _save_session_cache(client, psid, psidts)
    _install_stream_tool_flag(client, use_http3=bool(cfg.get("http3", True)))
    return client


THEMES: dict[str, dict[str, str]] = {
    "agy-dark": {
        "divider": "38;2;71;85;105",
        "prompt_gt": "1;38;2;96;165;250",
        "user_bg": "48;2;23;32;48",
        "user_fg": "38;2;226;232;240",
        "heading": "1;38;2;56;189;248",
        "heading2": "1;38;2;241;245;249",
        "code_inline": "48;2;30;41;59;38;2;147;197;253",
        "accent": "38;2;56;189;248",
        "accent_bold": "1;38;2;56;189;248",
        "bullet_ok": "38;2;74;222;128",
        "bullet_warn": "38;2;250;204;21",
        "bullet_err": "38;2;248;113;113",
        "mode_accept": "1;38;2;74;222;128",
        "mode_yolo": "1;38;2;250;204;21",
        "mode_ask": "1;38;2;56;189;248",
        "model": "1;38;2;241;245;249",
        "muted": "38;2;148;163;184",
        "cursor": "38;2;56;189;248",
        "sel_bg": "48;2;30;41;59;38;2;248;250;252",
    },
    "vibrant": {
        "divider": "38;2;99;102;241",
        "prompt_gt": "1;38;2;244;114;182",
        "user_bg": "48;2;30;24;58",
        "user_fg": "38;2;248;250;252",
        "heading": "1;38;2;34;211;238",
        "heading2": "1;38;2;244;114;182",
        "code_inline": "48;2;49;46;129;38;2;165;243;252",
        "accent": "38;2;34;211;238",
        "accent_bold": "1;38;2;244;114;182",
        "bullet_ok": "38;2;52;211;153",
        "bullet_warn": "38;2;251;191;36",
        "bullet_err": "38;2;251;113;133",
        "mode_accept": "1;38;2;52;211;153",
        "mode_yolo": "1;38;2;251;191;36",
        "mode_ask": "1;38;2;34;211;238",
        "model": "1;38;2;255;255;255",
        "muted": "38;2;165;180;252",
        "cursor": "38;2;244;114;182",
        "sel_bg": "48;2;49;46;129;38;2;255;255;255",
    },
    "emerald": {
        "divider": "38;2;52;115;92",
        "prompt_gt": "1;38;2;52;211;153",
        "user_bg": "48;2;16;38;32",
        "user_fg": "38;2;236;253;245",
        "heading": "1;38;2;52;211;153",
        "heading2": "1;38;2;167;243;208",
        "code_inline": "48;2;20;50;42;38;2;110;231;183",
        "accent": "38;2;45;212;191",
        "accent_bold": "1;38;2;52;211;153",
        "bullet_ok": "38;2;74;222;128",
        "bullet_warn": "38;2;250;204;21",
        "bullet_err": "38;2;248;113;113",
        "mode_accept": "1;38;2;74;222;128",
        "mode_yolo": "1;38;2;250;204;21",
        "mode_ask": "1;38;2;45;212;191",
        "model": "1;38;2;236;253;245",
        "muted": "38;2;134;179;162",
        "cursor": "38;2;52;211;153",
        "sel_bg": "48;2;20;50;42;38;2;236;253;245",
    },
    "minimal": {
        "divider": "2",
        "prompt_gt": "1;36",
        "user_bg": "48;5;236",
        "user_fg": "97",
        "heading": "1;36",
        "heading2": "1;97",
        "code_inline": "36",
        "accent": "36",
        "accent_bold": "1;36",
        "bullet_ok": "32",
        "bullet_warn": "33",
        "bullet_err": "31",
        "mode_accept": "1;32",
        "mode_yolo": "1;33",
        "mode_ask": "1;36",
        "model": "1;97",
        "muted": "2",
        "cursor": "36",
        "sel_bg": "7",
    },
}
ACTIVE_THEME = "agy-dark"


def get_theme(name: str | None = None) -> dict[str, str]:
    """Return ANSI color dictionary for the active or requested theme."""
    key = name or ACTIVE_THEME
    return THEMES.get(key, THEMES["agy-dark"])


def set_theme(name: str | None) -> str:
    """Activate a named theme (falling back to agy-dark if unknown)."""
    global ACTIVE_THEME
    key = (name or "agy-dark").strip().lower()
    if key not in THEMES:
        key = "agy-dark"
    ACTIVE_THEME = key
    return key


def tcolor(key: str) -> str:
    """Lookup an ANSI SGR color code from the active theme."""
    return get_theme().get(key, "0")


_RAW_MODE = False


def use_color(stream=None) -> bool:
    """Return True if ANSI styling should be used for the target stream."""
    if _RAW_MODE:
        return False
    target = stream or sys.stdout
    return bool(target.isatty() and not os.environ.get("NO_COLOR"))


def style(text: str, code: str, stream=None) -> str:
    """Apply ANSI SGR styling when writing to a color-capable TTY."""
    if not use_color(stream):
        return text
    return f"\033[{code}m{text}\033[0m"


ANSI_SGR_RE = re.compile(r"\033\[[0-9;]*m")


def term_width() -> int:
    """Return full terminal column width for edge-to-edge borders and dividers."""
    cols = shutil.get_terminal_size((80, 24)).columns
    return max(20, cols)


def short_cwd(cwd: str) -> str:
    """Shorten home directory prefix to ~ for compact display."""
    home = str(Path.home())
    if cwd == home:
        return "~"
    if cwd.startswith(home + "/"):
        return "~" + cwd[len(home):]
    return cwd


def print_divider() -> None:
    """Print a full-width horizontal rule in color-capable TTY output."""
    if use_color(sys.stdout):
        print(style("─" * term_width(), tcolor("divider")))


def print_status_bar(
    perm_mode: str, agent_mode: bool, plan_mode: bool, model_lbl: str, cwd: str
) -> None:
    """Print right-aligned, clearly highlighted mode/model/cwd bar on TTY output."""
    if not use_color(sys.stdout):
        return
    role = "plan" if plan_mode else ("agent" if agent_mode else "chat")
    cwd_s = short_cwd(cwd)
    plain = f"{perm_mode} · {role} · {model_lbl} · {cwd_s}"

    mode_key = {
        "yolo": "mode_yolo",
        "accept-edits": "mode_accept",
        "ask": "mode_ask",
    }.get(perm_mode, "mode_ask")
    mode_styled = style(perm_mode, tcolor(mode_key))
    role_styled = style(role, tcolor("bullet_warn") if plan_mode else tcolor("muted"))
    model_styled = style(model_lbl, tcolor("model"))
    cwd_styled = style(cwd_s, tcolor("muted"))
    sep = style(" · ", tcolor("muted"))
    styled = f"{mode_styled}{sep}{role_styled}{sep}{model_styled}{sep}{cwd_styled}"

    width = term_width()
    pad = " " * max(0, width - len(plain))
    print(f"{pad}{styled}")


def print_sent_prompt(lines: list[str]) -> None:
    """Render submitted user prompt with a distinct themed background bar."""
    if isinstance(sys.stdout, _ReplScreenLog) and not sys.stdout.paused:
        sys.stdout.add_sent_prompt(lines)
        was_paused = True
        sys.stdout.paused = True
    else:
        was_paused = False
    try:
        if not use_color(sys.stdout):
            for idx, line in enumerate(lines):
                prefix = "> " if idx == 0 else "  "
                print(f"{prefix}{line}")
            return
        width = term_width()
        bg = tcolor("user_bg")
        fg = tcolor("user_fg")
        gt = tcolor("prompt_gt")
        for idx, raw in enumerate(lines):
            prefix_ch = "> " if idx == 0 else "  "
            text = raw
            # Wrap long lines cleanly inside full-width background bar
            first_chunk = True
            while True:
                lead = prefix_ch if first_chunk else "  "
                avail = max(10, width - len(lead))
                chunk, text = text[:avail], text[avail:]
                pad = " " * max(0, width - len(lead) - len(chunk))
                lead_styled = f"\033[{bg};{gt}m{lead}" if (idx == 0 and first_chunk) else f"\033[{bg};{fg}m{lead}"
                sys.stdout.write(f"{lead_styled}\033[{bg};{fg}m{chunk}{pad}\033[0m\n")
                first_chunk = False
                if not text:
                    break
    finally:
        if was_paused and isinstance(sys.stdout, _ReplScreenLog):
            sys.stdout.paused = False


class _ReplScreenLog:
    """Tee stdout during REPL output so SIGWINCH can cleanly re-render dividers and bars."""

    _ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
    _BOX_TOP_RE = re.compile(r"^(╭(?:─\s+[^\s─]+\s+)?)(─{4,})$")

    def __init__(self, wrapped) -> None:
        self._wrapped = wrapped
        self.entries: list[tuple[str, object]] = []
        self._buf = ""
        self.paused = False

    def write(self, s: str) -> int:
        res = self._wrapped.write(s)
        if not self.paused and s:
            self._buf += s
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                self.entries.append(("line", line))
                if len(self.entries) > 600:
                    self.entries = self.entries[-500:]
        return res

    def flush(self) -> None:
        self._wrapped.flush()

    def isatty(self) -> bool:
        return self._wrapped.isatty()

    def fileno(self) -> int:
        return self._wrapped.fileno()

    def __getattr__(self, name: str):
        return getattr(self._wrapped, name)

    def add_sent_prompt(self, lines: list[str]) -> None:
        if self._buf:
            self.entries.append(("line", self._buf))
            self._buf = ""
        self.entries.append(("sent_prompt", list(lines)))

    def clear(self) -> None:
        self._buf = ""
        self.entries.clear()

    def replay(self) -> None:
        was_paused = self.paused
        self.paused = True
        w = term_width()
        div_c = tcolor("divider")
        try:
            for kind, data in self.entries:
                if kind == "sent_prompt":
                    print_sent_prompt(data)  # type: ignore[arg-type]
                    continue
                line = str(data)
                plain = self._ANSI_RE.sub("", line).rstrip("\r")
                if len(plain) >= 10 and set(plain) == {"─"}:
                    self._wrapped.write(style("─" * w, div_c) + "\n")
                elif plain.startswith("╰") and len(plain) >= 10 and set(plain[1:]) == {"─"}:
                    self._wrapped.write(f"\033[{div_c}m╰{'─' * max(1, w - 1)}\033[0m\n")
                else:
                    m = self._BOX_TOP_RE.match(plain)
                    if m:
                        prefix = m.group(1)
                        fill = "─" * max(4, w - len(prefix))
                        self._wrapped.write(f"\033[{div_c}m{prefix}{fill}\033[0m\n")
                    else:
                        self._wrapped.write(line + "\n")
            if self._buf:
                self._wrapped.write(self._buf)
        finally:
            self.paused = was_paused
    sys.stdout.flush()


def print_centered_banner(title: str, subtitle: str = "") -> None:
    """Print centered banner divider matching agy's compact banner."""
    if not use_color(sys.stdout):
        print(f"--- {title} ---")
        if subtitle:
            print(subtitle)
        return
    width = term_width()
    label = f" {title} "
    div_c = tcolor("divider")
    muted_c = tcolor("muted")
    if len(label) >= width - 4:
        print(style(label.strip(), muted_c))
    else:
        left = (width - len(label)) // 2
        right = width - len(label) - left
        print(
            style("─" * left, div_c)
            + style(label, muted_c)
            + style("─" * right, div_c)
        )
    if subtitle:
        pad = max(0, (width - len(subtitle)) // 2)
        print(style((" " * pad) + subtitle, muted_c))


_SUPERSCRIPT_MAP = str.maketrans(
    "0123456789+-=()nijkabcdefghoprstuvwxyzABDEGHIJKLMPRTUVW",
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱʲᵏᵃᵇᶜᵈᵉᶠᵍʰᵒᵖʳˢᵗᵘᵛʷˣʸᶻᴬᴮᴰᴱᴳᴴᴵᴶᴷᴸᴹᴾᴿᵀᵁⱽᵂ",
)
_SUBSCRIPT_MAP = str.maketrans(
    "0123456789+-=()aeijklmnoprstuvx",
    "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ",
)
_LATEX_BLACKBOARD = {
    "R": "ℝ",
    "N": "ℕ",
    "Z": "ℤ",
    "Q": "ℚ",
    "C": "ℂ",
    "P": "ℙ",
    "E": "𝔼",
}
_LATEX_SYMBOLS = [
    (r"\Leftrightarrow", "⇔"),
    (r"\Rightarrow", "⇒"),
    (r"\Leftarrow", "⇐"),
    (r"\rightarrow", "→"),
    (r"\leftarrow", "←"),
    (r"\therefore", "∴"),
    (r"\varnothing", "∅"),
    (r"\subseteq", "⊆"),
    (r"\supseteq", "⊇"),
    (r"\because", "∵"),
    (r"\emptyset", "∅"),
    (r"\approx", "≈"),
    (r"\partial", "∂"),
    (r"\epsilon", "ε"),
    (r"\varepsilon", "ε"),
    (r"\varphi", "φ"),
    (r"\vartheta", "ϑ"),
    (r"\mapsto", "↦"),
    (r"\otimes", "⊗"),
    (r"\oplus", "⊕"),
    (r"\propto", "∝"),
    (r"\subset", "⊂"),
    (r"\supset", "⊃"),
    (r"\exists", "∃"),
    (r"\forall", "∀"),
    (r"\notin", "∉"),
    (r"\equiv", "≡"),
    (r"\times", "×"),
    (r"\infty", "∞"),
    (r"\nabla", "∇"),
    (r"\lambda", "λ"),
    (r"\Lambda", "Λ"),
    (r"\langle", "⟨"),
    (r"\rangle", "⟩"),
    (r"\lfloor", "⌊"),
    (r"\rfloor", "⌋"),
    (r"\lceil", "⌈"),
    (r"\rceil", "⌉"),
    (r"\alpha", "α"),
    (r"\beta", "β"),
    (r"\gamma", "γ"),
    (r"\Gamma", "Γ"),
    (r"\delta", "δ"),
    (r"\Delta", "Δ"),
    (r"\theta", "θ"),
    (r"\Theta", "Θ"),
    (r"\sigma", "σ"),
    (r"\Sigma", "Σ"),
    (r"\omega", "ω"),
    (r"\Omega", "Ω"),
    (r"\kappa", "κ"),
    (r"\upsilon", "υ"),
    (r"\cdots", "…"),
    (r"\ldots", "…"),
    (r"\ddots", "⋱"),
    (r"\vdots", "⋮"),
    (r"\equiv", "≡"),
    (r"\cdot", "·"),
    (r"\prod", "∏"),
    (r"\iint", "∬"),
    (r"\oint", "∮"),
    (r"\lnot", "¬"),
    (r"\land", "∧"),
    (r"\dots", "…"),
    (r"\circ", "∘"),
    (r"\zeta", "ζ"),
    (r"\iota", "ι"),
    (r"\quad", " "),
    (r"\qquad", "  "),
    (r"\sum", "∑"),
    (r"\int", "∫"),
    (r"\leq", "≤"),
    (r"\geq", "≥"),
    (r"\neq", "≠"),
    (r"\sim", "∼"),
    (r"\cup", "∪"),
    (r"\cap", "∩"),
    (r"\neg", "¬"),
    (r"\lor", "∨"),
    (r"\iff", "⇔"),
    (r"\div", "÷"),
    (r"\eta", "η"),
    (r"\rho", "ρ"),
    (r"\tau", "τ"),
    (r"\phi", "φ"),
    (r"\Phi", "Φ"),
    (r"\chi", "χ"),
    (r"\psi", "ψ"),
    (r"\Psi", "Ψ"),
    (r"\ell", "ℓ"),
    (r"\pm", "±"),
    (r"\mp", "∓"),
    (r"\le", "≤"),
    (r"\ge", "≥"),
    (r"\ne", "≠"),
    (r"\to", "→"),
    (r"\in", "∈"),
    (r"\mu", "μ"),
    (r"\nu", "ν"),
    (r"\xi", "ξ"),
    (r"\Xi", "Ξ"),
    (r"\pi", "π"),
    (r"\Pi", "Π"),
]


def _extract_brace_arg(s: str, pos: int) -> tuple[str, int] | None:
    """Extract a {...} argument (with nested braces) starting at or after whitespace from pos."""
    n = len(s)
    while pos < n and s[pos].isspace():
        pos += 1
    if pos >= n or s[pos] != "{":
        return None
    depth = 0
    start = pos + 1
    i = pos
    while i < n:
        if s[i] == "{":
            depth += 1
        elif s[i] == "}":
            depth -= 1
            if depth == 0:
                return s[start:i], i + 1
        i += 1
    return None


def _to_script(text: str, mapping: dict[int, int], prefix: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    if all(ord(ch) in mapping for ch in cleaned):
        return cleaned.translate(mapping)
    return f"{prefix}({cleaned})" if len(cleaned) > 1 else f"{prefix}{cleaned}"


def format_latex_math(expr: str) -> str:
    """Convert LaTeX math expressions to clean Unicode text for terminal display."""
    s = (expr or "").strip()
    if not s:
        return ""

    s = re.sub(r"\\(?:left|right|displaystyle|limits)\b", "", s)
    s = re.sub(
        r"\\mathbb\{([A-Za-z])\}",
        lambda m: _LATEX_BLACKBOARD.get(m.group(1), m.group(1)),
        s,
    )
    for _ in range(3):
        s_new = re.sub(
            r"\\(?:text|mathrm|mathbf|mathit|mathsf|mathtt|operatorname)\{([^{}]*)\}",
            r"\1",
            s,
        )
        if s_new == s:
            break
        s = s_new

    # Handle \frac, \dfrac, \tfrac recursively
    out_parts: list[str] = []
    i = 0
    while i < len(s):
        matched_cmd = False
        for cmd in (r"\dfrac", r"\tfrac", r"\frac"):
            if s.startswith(cmd, i) and (i + len(cmd) == len(s) or not s[i + len(cmd)].isalpha()):
                a1 = _extract_brace_arg(s, i + len(cmd))
                if a1 is not None:
                    a2 = _extract_brace_arg(s, a1[1])
                    if a2 is not None:
                        num = format_latex_math(a1[0])
                        den = format_latex_math(a2[0])
                        num_s = num if re.fullmatch(r"[A-Za-z0-9α-ωΑ-Ω₀-₉⁰-⁹]+", num) else f"({num})"
                        den_s = den if re.fullmatch(r"[A-Za-z0-9α-ωΑ-Ω₀-₉⁰-⁹]+", den) else f"({den})"
                        out_parts.append(f"{num_s}/{den_s}")
                        i = a2[1]
                        matched_cmd = True
                        break
        if matched_cmd:
            continue
        if s.startswith(r"\sqrt", i) and (i + 5 == len(s) or not s[i + 5].isalpha()):
            j = i + 5
            root_n = ""
            while j < len(s) and s[j].isspace():
                j += 1
            if j < len(s) and s[j] == "[":
                end_b = s.find("]", j + 1)
                if end_b != -1:
                    root_n = _to_script(format_latex_math(s[j + 1 : end_b]), _SUPERSCRIPT_MAP, "^")
                    j = end_b + 1
            a1 = _extract_brace_arg(s, j)
            if a1 is not None:
                inner = format_latex_math(a1[0])
                inner_s = inner if re.fullmatch(r"[A-Za-z0-9α-ωΑ-Ω]+", inner) else f"({inner})"
                out_parts.append(f"{root_n}√{inner_s}")
                i = a1[1]
                continue
        out_parts.append(s[i])
        i += 1
    s = "".join(out_parts)

    for cmd, sym in _LATEX_SYMBOLS:
        s = re.sub(re.escape(cmd) + r"(?![A-Za-z])", sym, s)

    s = s.replace(r"\|", "‖")
    s = re.sub(r"\\[,;:!]", " ", s)

    s = re.sub(
        r"\^\{([^{}]*)\}",
        lambda m: _to_script(m.group(1), _SUPERSCRIPT_MAP, "^"),
        s,
    )
    s = re.sub(
        r"\^([A-Za-z0-9])",
        lambda m: _to_script(m.group(1), _SUPERSCRIPT_MAP, "^"),
        s,
    )
    s = re.sub(
        r"_\{([^{}]*)\}",
        lambda m: _to_script(m.group(1), _SUBSCRIPT_MAP, "_"),
        s,
    )
    s = re.sub(
        r"_([A-Za-z0-9])",
        lambda m: _to_script(m.group(1), _SUBSCRIPT_MAP, "_"),
        s,
    )

    s = s.replace("{", "").replace("}", "")
    return " ".join(s.split())


def format_inline_markdown(text: str) -> str:
    """Format inline markdown spans (code, math, images, links, bold/italic/strike/highlight) with ANSI codes."""
    stashed: list[str] = []
    code_c = tcolor("code_inline")
    accent_c = tcolor("accent")

    def _stash(styled: str) -> str:
        idx = len(stashed)
        stashed.append(styled)
        return f"\x00SPAN{idx}\x00"

    def _stash_code(match: re.Match) -> str:
        return _stash(f"\033[{code_c}m {match.group(1)} \033[0m")

    def _stash_math(match: re.Match) -> str:
        raw_expr = match.group(1)
        if re.fullmatch(r"[\d,.\s+-]+", raw_expr):
            return match.group(0)
        rendered = format_latex_math(raw_expr)
        return _stash(f"\033[{accent_c}m{rendered}\033[0m")

    def _format_link(match: re.Match, is_img: bool = False) -> str:
        label = match.group(1)
        url = match.group(2)
        if is_img:
            label = f"[img: {label or 'image'}]"
        elif label.startswith(("http://", "https://")) and len(label) > 42:
            short = re.sub(r"^https?://(?:www\.)?", "", label)
            if len(short) > 42:
                short = short[:41].rstrip("/") + "…"
            label = short
        return f"\033]8;;{url}\033\\\033[4;{accent_c}m{label}\033[0m\033]8;;\033\\"

    out = re.sub(r"`([^`\n]+)`", _stash_code, text)
    out = re.sub(r"\\\((.+?)\\\)", _stash_math, out)
    out = re.sub(r"(?<!\\)\$(?!\s)([^$\n]+?)(?<!\s)\$(?!\d)", _stash_math, out)

    out = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", lambda m: _format_link(m, is_img=True), out)
    out = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", lambda m: _format_link(m, is_img=False), out)

    out = re.sub(r"~~([^~\n]+)~~", r"\033[9m\1\033[0m", out)
    hl_code = "7" if ACTIVE_THEME == "minimal" else "48;2;66;58;20;38;2;254;240;138"
    out = re.sub(r"==([^=\n]+)==", rf"\033[{hl_code}m \1 \033[0m", out)

    out = re.sub(r"\*\*\*([^*\n]+)\*\*\*", r"\033[1;3m\1\033[0m", out)
    out = re.sub(r"\*\*([^*\n]+)\*\*", r"\033[1m\1\033[0m", out)
    out = re.sub(r"(?<![A-Za-z0-9_])__([^_\n]+)__(?![A-Za-z0-9_])", r"\033[1m\1\033[0m", out)
    out = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\033[3m\1\033[0m", out)
    out = re.sub(r"(?<![A-Za-z0-9_])_([^_\n]+)_(?![A-Za-z0-9_])", r"\033[3m\1\033[0m", out)

    for idx, styled in enumerate(stashed):
        out = out.replace(f"\x00SPAN{idx}\x00", styled)
    return out


class MarkdownStreamWriter:
    """Line-buffered ANSI markdown formatter with optional typing animation."""

    def __init__(
        self, formatted: bool, animate: bool, delay_ms: float = 8.0, indent: str = ""
    ) -> None:
        self.formatted = formatted
        self.animate = animate and delay_ms > 0
        self.delay_ms = delay_ms
        self.indent = indent if formatted else ""
        self.in_code_block = False
        self.in_math_block = False
        self.buf = ""
        self._table_rows: list[str] = []
        self._cursor_shown = False
        self._in_steps = False
        self._step_num = 0

    def _indent_line(self, rendered: str) -> str:
        if self.indent and rendered:
            return self.indent + rendered
        return rendered

    @staticmethod
    def _is_table_line(line: str) -> bool:
        s = line.strip()
        return s.startswith("|") and s.endswith("|") and s.count("|") >= 2

    @staticmethod
    def _parse_row(line: str) -> list[str]:
        return [c.strip() for c in line.strip().strip("|").split("|")]

    @staticmethod
    def _is_sep_row(cells: list[str]) -> bool:
        return bool(cells) and all(re.match(r"^:?-{2,}:?$", c) for c in cells)

    @staticmethod
    def _wrap_cell(text: str, width: int) -> list[str]:
        if len(text) <= width:
            return [text]
        words = text.split(" ")
        out: list[str] = []
        cur = ""
        for w in words:
            while len(w) > width:
                if cur:
                    out.append(cur)
                    cur = ""
                out.append(w[:width])
                w = w[width:]
            if not cur:
                cur = w
            elif len(cur) + 1 + len(w) <= width:
                cur += " " + w
            else:
                out.append(cur)
                cur = w
        if cur:
            out.append(cur)
        return out or [""]

    def render_table(self, raw_rows: list[str]) -> list[str]:
        """Render a markdown table with Unicode box borders fitted to terminal width."""
        parsed = [self._parse_row(r) for r in raw_rows]
        has_sep = len(parsed) >= 2 and self._is_sep_row(parsed[1])
        if not has_sep and len(parsed) < 2:
            return [self.render_line(r) for r in raw_rows]

        ncols = max(len(r) for r in parsed)
        alignments: list[str] = ["left"] * ncols
        if has_sep:
            for c_idx, sep_cell in enumerate(parsed[1][:ncols]):
                sc = sep_cell.strip()
                if sc.startswith(":") and sc.endswith(":"):
                    alignments[c_idx] = "center"
                elif sc.endswith(":"):
                    alignments[c_idx] = "right"
        data_rows: list[tuple[bool, list[str]]] = []
        for idx, cells in enumerate(parsed):
            if idx == 1 and has_sep:
                continue
            padded = cells + [""] * (ncols - len(cells))
            data_rows.append((idx == 0 and has_sep, padded))

        if not data_rows:
            return [self.render_line(r) for r in raw_rows]

        max_w = max(30, term_width() - len(self.indent))
        # Overhead per row: │ + (space + col + space + │) * ncols -> 1 + 3*ncols
        avail = max(ncols * 4, max_w - (1 + 3 * ncols))
        natural = [
            max((len(r[1][c]) for r in data_rows), default=3) for c in range(ncols)
        ]
        natural = [max(3, w) for w in natural]
        total_nat = sum(natural)
        if total_nat <= avail:
            widths = natural
        else:
            widths = [max(4, int(w * avail / total_nat)) for w in natural]
            while sum(widths) > avail:
                widest = max(range(ncols), key=lambda i: widths[i])
                if widths[widest] <= 4:
                    break
                widths[widest] -= 1

        div_c = tcolor("divider")
        head_c = tcolor("heading")

        def _border(left: str, mid: str, right: str) -> str:
            segs = ["─" * (w + 2) for w in widths]
            return self._indent_line(f"\033[{div_c}m{left}{mid.join(segs)}{right}\033[0m")

        out: list[str] = [_border("┌", "┬", "┐")]
        for r_idx, (is_hdr, cells) in enumerate(data_rows):
            wrapped_cols = [self._wrap_cell(cells[c], widths[c]) for c in range(ncols)]
            row_height = max(len(wc) for wc in wrapped_cols)
            for line_i in range(row_height):
                parts: list[str] = []
                for c in range(ncols):
                    raw_txt = wrapped_cols[c][line_i] if line_i < len(wrapped_cols[c]) else ""
                    styled_txt = (
                        f"\033[{head_c}m{raw_txt}\033[0m"
                        if is_hdr
                        else format_inline_markdown(raw_txt)
                    )
                    vis_len = len(ANSI_SGR_RE.sub("", styled_txt))
                    pad_total = max(0, widths[c] - vis_len)
                    align = alignments[c]
                    if align == "right":
                        lpad, rpad = pad_total, 0
                    elif align == "center":
                        lpad = pad_total // 2
                        rpad = pad_total - lpad
                    else:
                        lpad, rpad = 0, pad_total
                    parts.append(f" {' ' * lpad}{styled_txt}{' ' * rpad} ")
                bar = f"\033[{div_c}m│\033[0m"
                out.append(self._indent_line(bar + bar.join(parts) + bar))
            if is_hdr and r_idx < len(data_rows) - 1:
                out.append(_border("├", "┼", "┤"))
        out.append(_border("└", "┴", "┘"))
        return out

    def render_line(self, line: str) -> str:
        """Render a single line as agy-style ANSI markdown."""
        if not self.formatted:
            return line

        width = max(30, term_width() - len(self.indent))
        div_c = tcolor("divider")
        muted_c = tcolor("muted")
        head_c = tcolor("heading")
        head2_c = tcolor("heading2")
        accent_c = tcolor("accent")
        fence = re.match(r"^\s*```(.*)$", line)
        if fence:
            if not self.in_code_block:
                self.in_code_block = True
                lang = fence.group(1).strip()
                prefix = f"╭─ {lang} " if lang else "╭"
                fill = max(4, width - len(prefix))
                return self._indent_line(f"\033[{div_c}m{prefix}{'─' * fill}\033[0m")
            self.in_code_block = False
            return self._indent_line(f"\033[{div_c}m╰{'─' * (width - 1)}\033[0m")

        if self.in_code_block:
            return self._indent_line(f"\033[{div_c}m│\033[0m \033[38;5;252m{line}\033[0m")

        stripped = line.strip()
        if not self.in_math_block:
            m_one = re.match(r"^\$\$(.+)\$\$$", stripped) or re.match(r"^\\\[(.+)\\\]$", stripped)
            if m_one:
                expr = format_latex_math(m_one.group(1))
                return self._indent_line(f"  \033[{div_c}m│\033[0m \033[{accent_c}m{expr}\033[0m")
            if stripped in ("$$", r"\["):
                self.in_math_block = True
                prefix = "╭─ math "
                fill = max(4, width - len(prefix))
                return self._indent_line(f"\033[{div_c}m{prefix}{'─' * fill}\033[0m")
        else:
            if stripped in ("$$", r"\]"):
                self.in_math_block = False
                return self._indent_line(f"\033[{div_c}m╰{'─' * (width - 1)}\033[0m")
            expr = format_latex_math(line)
            return self._indent_line(f"\033[{div_c}m│\033[0m \033[{accent_c}m{expr}\033[0m")

        if re.match(r"^\s*([-*_])\1{2,}\s*$", line):
            return self._indent_line(f"\033[{div_c}m{'─' * width}\033[0m")

        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading:
            level = len(heading.group(1))
            content = format_inline_markdown(heading.group(2))
            if level == 1:
                return self._indent_line(f"\033[{head_c}m{content}\033[0m")
            if level == 2:
                return self._indent_line(f"\033[{head2_c}m{content}\033[0m")
            if level == 3:
                return self._indent_line(f"\033[1m{content}\033[0m")
            return self._indent_line(f"\033[1;{muted_c}m{content}\033[0m")

        quote = re.match(r"^(>+)\s?(.*)$", line)
        if quote:
            depth = len(quote.group(1))
            q_body = quote.group(2)
            bars = f"\033[{div_c}m{'│ ' * depth}\033[0m"
            m_callout = re.match(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$", q_body, re.I)
            if m_callout:
                ctype = m_callout.group(1).upper()
                rest = m_callout.group(2).strip()
                c_map = {
                    "NOTE": ("ℹ", accent_c),
                    "TIP": ("✦", tcolor("bullet_ok")),
                    "IMPORTANT": ("❗", head_c),
                    "WARNING": ("⚠", tcolor("bullet_warn")),
                    "CAUTION": ("✖", tcolor("bullet_err")),
                }
                icon, c_code = c_map.get(ctype, ("ℹ", accent_c))
                badge = f"\033[1;{c_code}m{icon} {ctype}\033[0m"
                tail = f" {format_inline_markdown(rest)}" if rest else ""
                return self._indent_line(f"{bars}{badge}{tail}")
            return self._indent_line(f"{bars}\033[{muted_c};3m{format_inline_markdown(q_body)}\033[0m")

        task = re.match(r"^(\s*)[-*+]\s+\[([ xX])\]\s+(.*)$", line)
        if task:
            indent, state, rest = task.group(1), task.group(2), task.group(3)
            if state.lower() == "x":
                box = f"\033[{tcolor('bullet_ok')}m☑\033[0m"
                txt = f"\033[{muted_c}m{format_inline_markdown(rest)}\033[0m"
            else:
                box = f"\033[{muted_c}m☐\033[0m"
                txt = format_inline_markdown(rest)
            return self._indent_line(f"{indent}{box} {txt}")

        bullet = re.match(r"^(\s*)[-*+]\s+(.*)$", line)
        if bullet:
            indent, rest = bullet.group(1), bullet.group(2)
            return self._indent_line(f"{indent}\033[{accent_c}m•\033[0m {format_inline_markdown(rest)}")

        ordered = re.match(r"^(\s*)(\d+\.)\s+(.*)$", line)
        if ordered:
            indent, num, rest = ordered.group(1), ordered.group(2), ordered.group(3)
            return self._indent_line(f"{indent}\033[{accent_c}m{num}\033[0m {format_inline_markdown(rest)}")

        return self._indent_line(format_inline_markdown(line))

    @staticmethod
    def _split_ansi_units(text: str) -> list[tuple[str, str]]:
        """Split text into (unit_str, active_sgr_after_unit) pairs without breaking ANSI codes."""
        units: list[tuple[str, str]] = []
        pending_ansi = ""
        active_sgr = ""
        pos = 0
        for match in ANSI_SGR_RE.finditer(text):
            start, end = match.span()
            for ch in text[pos:start]:
                units.append((pending_ansi + ch, active_sgr))
                pending_ansi = ""
            code = match.group(0)
            pending_ansi += code
            active_sgr = "" if code == "\033[0m" else (active_sgr + code)
            pos = end
        for ch in text[pos:]:
            units.append((pending_ansi + ch, active_sgr))
            pending_ansi = ""
        if pending_ansi:
            if units:
                last_text, _ = units[-1]
                units[-1] = (last_text + pending_ansi, active_sgr)
            else:
                units.append((pending_ansi, active_sgr))
        return units

    async def _write_animated_line(self, rendered: str, newline: bool = True) -> None:
        """Write a rendered line, optionally with a smooth cursor typing animation."""
        if not self.animate or not rendered:
            sys.stdout.write(rendered + ("\n" if newline else ""))
            sys.stdout.flush()
            return

        units = self._split_ansi_units(rendered)
        if not units:
            sys.stdout.write("\n" if newline else "")
            sys.stdout.flush()
            return

        step = max(2, len(units) // 45)
        ticks = max(1, (len(units) + step - 1) // step)
        delay = min(max(0.002, self.delay_ms / 1000.0), 0.45 / ticks)
        prev_sgr = ""

        try:
            for idx in range(0, len(units), step):
                chunk_units = units[idx : idx + step]
                chunk_str = "".join(u[0] for u in chunk_units)
                end_sgr = chunk_units[-1][1]
                if self._cursor_shown:
                    sys.stdout.write("\033[1D\033[K")
                    if prev_sgr:
                        sys.stdout.write(prev_sgr)
                sys.stdout.write(chunk_str + "\033[36m▍\033[0m")
                sys.stdout.flush()
                self._cursor_shown = True
                prev_sgr = end_sgr
                await asyncio.sleep(delay)
        finally:
            if self._cursor_shown:
                sys.stdout.write("\033[1D\033[K")
                self._cursor_shown = False
            if newline:
                sys.stdout.write("\n")
            sys.stdout.flush()

    async def _flush_table(self) -> None:
        if not self._table_rows:
            return
        rows = self._table_rows
        self._table_rows = []
        for rendered in self.render_table(rows):
            await self._write_animated_line(rendered, newline=True)

    def _transform_step_line(self, line: str) -> tuple[bool, list[str]]:
        """Transform a single line inside a <Steps> block when outside code fences."""
        s = line.strip()
        if re.match(r"^<Steps\b[^>]*>$", s, re.IGNORECASE):
            self._in_steps = True
            self._step_num = 0
            return True, []
        if re.match(r"^</Steps>$", s, re.IGNORECASE):
            self._in_steps = False
            self._step_num = 0
            return True, []
        m = re.match(r"^<Step\b([^>]*)>(.*)$", s, re.IGNORECASE)
        if m:
            self._step_num += 1
            attrs = _parse_xml_attrs(m.group(1) or "")
            title = attrs.get("title", "")
            subtitle = attrs.get("subtitle", "")
            header = f"**{self._step_num}. {title}**" if title else f"**Step {self._step_num}**"
            if subtitle:
                header += f" *({subtitle})*"
            trailing = re.sub(r"</Step>\s*$", "", m.group(2) or "", flags=re.IGNORECASE).strip()
            out = [header]
            if trailing:
                out.append(f"  {trailing}")
            return True, out
        if re.match(r"^</Step>$", s, re.IGNORECASE):
            return True, [""]
        if self._in_steps and s:
            cleaned = re.sub(r"</Step>\s*$", "", s, flags=re.IGNORECASE).strip()
            return True, [f"  {cleaned}"] if cleaned else []
        return False, [line]

    async def _emit_line(self, line: str) -> None:
        if self.formatted and not self.in_code_block and self._is_table_line(line):
            self._table_rows.append(line)
            return
        await self._flush_table()
        if not self.in_code_block and not line.strip().startswith("```"):
            handled, out_lines = self._transform_step_line(line)
            if handled:
                for ol in out_lines:
                    await self._write_animated_line(self.render_line(ol), newline=True)
                return
        await self._write_animated_line(self.render_line(line), newline=True)

    async def feed(self, text: str) -> None:
        """Buffer incoming text and emit completed lines (and box-drawn tables)."""
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            await self._emit_line(line)

    async def finish(self) -> None:
        """Flush any trailing partial line, pending table, and close open code fences."""
        if self.buf:
            line = self.buf
            self.buf = ""
            await self._emit_line(line)
        await self._flush_table()
        if self.in_code_block or self.in_math_block:
            self.in_code_block = False
            self.in_math_block = False
            if self.formatted:
                width = max(30, term_width() - len(self.indent))
                sys.stdout.write(f"{self.indent}\033[{tcolor('divider')}m╰{'─' * (width - 1)}\033[0m\n")
                sys.stdout.flush()


def rl_style(text: str, code: str) -> str:
    """Apply readline-safe ANSI SGR styling (wrapped in \\001/\\002)."""
    if not use_color(sys.stdout):
        return text
    return f"\001\033[{code}m\002{text}\001\033[0m\002"


MODEL_DISPLAY_NAMES = {
    "auto": "Auto Route",
    "e6fa609c3fa255c0": "Gemini 4 Neon",
    "56fdd199312815e2": "Gemini Helium",
    "8c46e95b1a07cecc": "Gemini Flash-Lite",
    "gemini-pro": "Gemini 4 Neon",
    "gemini-flash": "Gemini Helium",
    "gemini-flash-lite": "Gemini Flash-Lite",
    "gemini-pro-plus": "Gemini 4 Neon Plus",
    "gemini-flash-plus": "Gemini Helium Plus",
    "gemini-flash-lite-plus": "Gemini Flash-Lite Plus",
    "gemini-pro-advanced": "Gemini 4 Neon Advanced",
    "gemini-flash-advanced": "Gemini Helium Advanced",
    "gemini-flash-lite-advanced": "Gemini Flash-Lite Advanced",
}


def model_label(model_id: str | None, cfg: dict) -> str:
    """Return a clear display name for a configured model id/name."""
    custom_names = cfg.get("model_display_names") if isinstance(cfg, dict) else None
    if isinstance(custom_names, dict):
        for key in (model_id or "default", model_id or ""):
            if key and key in custom_names:
                return str(custom_names[key])
    if not model_id:
        return "Gemini Default"
    if model_id in MODEL_DISPLAY_NAMES:
        return MODEL_DISPLAY_NAMES[model_id]
    aliases = merged_aliases(cfg)
    for preferred in ("pro", "flash", "lite"):
        if aliases.get(preferred) == model_id:
            return MODEL_DISPLAY_NAMES.get(preferred, preferred)
    for alias, target in aliases.items():
        if target == model_id:
            return custom_names.get(alias, alias) if isinstance(custom_names, dict) else alias
    return model_id


def setup_readline(cfg: dict):
    """Configure readline history and slash-command completion for REPL."""
    try:
        import readline
    except ImportError:
        return lambda: None

    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    readline.set_history_length(500)
    if HISTORY_PATH.exists():
        try:
            readline.read_history_file(str(HISTORY_PATH))
        except OSError:
            pass

    aliases = sorted(merged_aliases(cfg).keys())

    def completer(text: str, state: int):
        buf = readline.get_line_buffer().lstrip()
        if buf.startswith("/model ") or buf.startswith("\\model "):
            options = [a for a in aliases if a.startswith(text)]
        elif buf.startswith("/mode ") or buf.startswith("\\mode "):
            options = [m for m in PERMISSION_MODES if m.startswith(text)]
        elif buf.startswith("/theme ") or buf.startswith("\\theme "):
            options = [t for t in sorted(THEMES.keys()) if t.startswith(text)]
        elif buf.startswith("/"):
            options = [c for c in REPL_COMMANDS if c.startswith(text)]
        elif buf.startswith("\\"):
            bs_cmds = ["\\" + c[1:] for c in REPL_COMMANDS] + ["\\rsume", "\\agy-rsume"]
            options = [c for c in bs_cmds if c.startswith(text)]
        else:
            options = []
        return options[state] if state < len(options) else None

    readline.set_completer(completer)
    readline.set_completer_delims(" \t\n")
    readline.parse_and_bind("tab: complete")
    readline.parse_and_bind(r'"\C-o": "\C-u/expand\n"')
    readline.parse_and_bind(r'"\e[Z": "\C-u/mode\n"')
    try:
        import ctypes

        for libname in ("libreadline.so.8", "libreadline.so"):
            try:
                rl_lib = ctypes.CDLL(libname)
                ctypes.c_int.in_dll(rl_lib, "rl_catch_sigwinch").value = 0
                break
            except OSError:
                continue
    except Exception:
        pass

    def save_history() -> None:
        try:
            HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
            readline.write_history_file(str(HISTORY_PATH))
            _safe_chmod(HISTORY_PATH, 0o600)
        except OSError:
            pass

    return save_history


class Spinner:
    """Lightweight async stderr spinner cleared before output."""

    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self, label: str = "Thinking...") -> None:
        self.label = label
        self.enabled = bool(
            not _RAW_MODE
            and sys.stderr.isatty()
            and sys.stdout.isatty()
            and not os.environ.get("NO_COLOR")
        )
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self.enabled and self._task is None:
            self._task = asyncio.create_task(self._spin())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
            sys.stderr.write("\r\033[2K")
            sys.stderr.flush()

    async def _spin(self) -> None:
        i = 0
        t0 = time.monotonic()
        while True:
            frame = self.FRAMES[i % len(self.FRAMES)]
            elapsed = int(time.monotonic() - t0)
            lbl = f"{self.label} {elapsed}s" if elapsed >= 5 else self.label
            max_w = max(20, shutil.get_terminal_size((80, 24)).columns - 6)
            if len(lbl) > max_w:
                lbl = lbl[: max_w - 1].rstrip() + "…"
            sys.stderr.write(
                f"\r\033[2K{style(frame, '36', sys.stderr)} {style(lbl, tcolor('muted'), sys.stderr)}"
            )
            sys.stderr.flush()
            i += 1
            await asyncio.sleep(0.08)


def format_thought_line(thoughts: str, elapsed: float) -> str:
    """Format a compact agy-style thought preview line."""
    first = ""
    for ln in thoughts.splitlines():
        s = ln.strip()
        if s:
            first = s
            break
    if len(first) > 72:
        first = first[:69] + "..."
    label = f"Thought for {elapsed:.1f}s"
    if first:
        label += f" ({first})"
    return f"{style('○', '36')} {style(label, tcolor('muted'))}"


_TOOL_TAG_PREFIX_RE = re.compile(r"<\s*(?:run|read|write|edit|view|watch)\b", re.IGNORECASE)


def _thought_spinner_preview(thoughts: str, max_chars: int = 55) -> str:
    """Return a short single-line preview of the latest thought line for the spinner."""
    last_line = ""
    for ln in reversed((thoughts or "").splitlines()):
        cleaned = ln.strip().strip("*#`").strip()
        if cleaned:
            last_line = " ".join(cleaned.split())
            break
    if not last_line:
        return ""
    if len(last_line) > max_chars:
        return last_line[: max_chars - 1].rstrip() + "…"
    return last_line


def _install_stream_tool_flag(client, use_http3: bool = True) -> None:
    """Inject web app tool flag inner[49]=40 and optional HTTP/3 on StreamGenerate requests."""
    session = getattr(client, "client", None) if client is not None else None
    if session is None or getattr(session, "_gem_f49_patched", False):
        return
    orig_stream = session.stream
    h3_ver = None
    if use_http3:
        try:
            from curl_cffi.const import CurlHttpVersion

            h3_ver = CurlHttpVersion.V3
        except Exception:
            h3_ver = None

    def _patched_stream(method, url, *args, **kwargs):
        data = kwargs.get("data")
        if (
            method == "POST"
            and "StreamGenerate" in str(url)
            and isinstance(data, dict)
            and "f.req" in data
        ):
            if h3_ver is not None and "http_version" not in kwargs:
                kwargs = {**kwargs, "http_version": h3_ver}
            try:
                outer = json.loads(data["f.req"])
                if isinstance(outer, list) and len(outer) >= 2 and isinstance(outer[1], str):
                    inner = json.loads(outer[1])
                    if isinstance(inner, list) and len(inner) > 49 and inner[49] is None:
                        inner[49] = 40
                        outer[1] = json.dumps(inner, separators=(",", ":"))
                        kwargs = {
                            **kwargs,
                            "data": {**data, "f.req": json.dumps(outer, separators=(",", ":"))},
                        }
            except Exception:
                pass
        return orig_stream(method, url, *args, **kwargs)

    session.stream = _patched_stream
    session._gem_f49_patched = True


def _patch_skip_extra_rpcs(client):
    """Disable per-turn _sync_activity and _fetch_usage_info RPCs, returning originals."""
    _install_stream_tool_flag(client)
    orig_sync = getattr(client, "_sync_activity", None) if client is not None else None
    orig_usage = getattr(client, "_fetch_usage_info", None) if client is not None else None
    if client is None or orig_sync is None or orig_usage is None:
        return None, None

    async def _noop_sync() -> None:
        client.last_activity_time = time.time()

    async def _noop_usage() -> None:
        return None

    client._sync_activity = _noop_sync
    client._fetch_usage_info = _noop_usage
    return orig_sync, orig_usage


def _restore_extra_rpcs(client, orig_sync, orig_usage) -> None:
    """Restore _sync_activity and _fetch_usage_info on a client if patched."""
    if client is not None and orig_sync is not None and orig_usage is not None:
        client._sync_activity = orig_sync
        client._fetch_usage_info = orig_usage


async def print_stream(
    chunks,
    on_first_chunk=None,
    cfg: dict | None = None,
    out_images: list | None = None,
    on_thought=None,
) -> tuple[str, str]:
    """Print streamed ModelOutput chunks cleanly and return (reply_text, thoughts_text)."""
    streamed = False
    last_text = ""
    parts: list[str] = []
    thoughts_parts: list[str] = []
    last_thoughts = ""
    thought_start: float | None = None
    thought_printed = False
    started = False
    conf = cfg or {}
    formatted = use_color(sys.stdout) and bool(conf.get("format_markdown", True))
    delay_ms = float(conf.get("typing_delay_ms", 8))
    animate = (not _RAW_MODE) and sys.stdout.isatty() and bool(conf.get("typing_animation", True)) and delay_ms > 0
    show_thoughts = (not _RAW_MODE) and sys.stdout.isatty() and bool(conf.get("show_thoughts_preview", True))
    indent = "  " if formatted else ""
    writer = (
        MarkdownStreamWriter(formatted, animate, delay_ms, indent=indent)
        if (formatted or animate)
        else None
    )

    async def _maybe_print_thought() -> None:
        nonlocal thought_printed
        if thought_printed or not show_thoughts:
            return
        full_t = last_thoughts or "".join(thoughts_parts)
        if not full_t.strip():
            return
        dt = max(0.1, time.monotonic() - (thought_start or time.monotonic()))
        print(format_thought_line(full_t, dt))
        thought_printed = True

    async for chunk in chunks:
        t_delta = getattr(chunk, "thoughts_delta", "") or ""
        t_full = getattr(chunk, "thoughts", "") or ""
        if t_delta or t_full:
            if thought_start is None:
                thought_start = time.monotonic()
            if t_delta:
                thoughts_parts.append(t_delta)
            if t_full:
                last_thoughts = t_full
            if not started and on_thought is not None:
                preview = _thought_spinner_preview(last_thoughts or "".join(thoughts_parts))
                if preview:
                    on_thought(preview)

        delta = chunk.text_delta or ""
        text = chunk.text or ""
        if not started and (delta or text):
            started = True
            if on_first_chunk is not None:
                await on_first_chunk()
            await _maybe_print_thought()
        if delta:
            parts.append(delta)
            joined = "".join(parts)
            cut_idx = joined.lower().find("<elicitationsgroup")
            if cut_idx == -1:
                emit = delta
            else:
                prev_len = len(joined) - len(delta)
                emit = joined[prev_len:cut_idx] if prev_len < cut_idx else ""
            if emit:
                if writer is not None:
                    await writer.feed(emit)
                else:
                    print(emit, end="", flush=True)
            streamed = True
        if text:
            last_text = text
        c_imgs = getattr(chunk, "images", None)
        if c_imgs and out_images is not None:
            out_images.clear()
            out_images.extend(c_imgs)

    if not started and on_first_chunk is not None:
        await on_first_chunk()
    await _maybe_print_thought()
    if not streamed and last_text:
        if writer is not None:
            await writer.feed(last_text)
        else:
            print(last_text, end="", flush=True)
    if writer is not None:
        await writer.finish()
        if not last_text and not parts:
            print()
    else:
        print()
    return (last_text or "".join(parts)), (last_thoughts or "".join(thoughts_parts))


_STEPS_BLOCK_RE = re.compile(
    r"<Steps\b[^>]*>(.*?)(?:</Steps>|\Z)",
    re.DOTALL | re.IGNORECASE,
)
_STEP_ITEM_RE = re.compile(
    r"<Step\b([^>]*)>(.*?)(?:</Step>|\Z)",
    re.DOTALL | re.IGNORECASE,
)
_XML_ATTR_RE = re.compile(r'(\w+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')


def _parse_xml_attrs(attr_str: str) -> dict[str, str]:
    """Parse XML-style key="value" or key='value' attributes."""
    return {
        k.lower(): (v1 if v1 else v2).strip()
        for k, v1, v2 in _XML_ATTR_RE.findall(attr_str or "")
    }


def format_rich_tags(text: str) -> str:
    """Convert Gemini Web rich XML tags like <Steps>/<Step> outside code fences into clean markdown."""
    parts = text.split("```")
    for i in range(0, len(parts), 2):
        def _replace_steps(m: re.Match) -> str:
            step_blocks: list[str] = []
            for idx, sm in enumerate(_STEP_ITEM_RE.finditer(m.group(1) or ""), 1):
                attrs = _parse_xml_attrs(sm.group(1) or "")
                title = attrs.get("title", "")
                subtitle = attrs.get("subtitle", "")
                header = f"**{idx}. {title}**" if title else f"**Step {idx}**"
                if subtitle:
                    header += f" *({subtitle})*"
                body_lines = [
                    "  " + ln.strip()
                    for ln in (sm.group(2) or "").splitlines()
                    if ln.strip()
                ]
                step_blocks.append("\n".join([header, *body_lines]))
            return "\n\n".join(step_blocks) if step_blocks else ""

        parts[i] = _STEPS_BLOCK_RE.sub(_replace_steps, parts[i])
    return "```".join(parts)


async def render_reply(reply: str, cfg: dict | None = None) -> None:
    """Render a complete non-streamed reply using TTY formatting/animation when enabled."""
    reply = format_rich_tags(reply)
    conf = cfg or {}
    formatted = use_color(sys.stdout) and bool(conf.get("format_markdown", True))
    delay_ms = float(conf.get("typing_delay_ms", 8))
    animate = (not _RAW_MODE) and sys.stdout.isatty() and bool(conf.get("typing_animation", True)) and delay_ms > 0
    indent = "  " if formatted else ""
    if formatted or animate:
        writer = MarkdownStreamWriter(formatted, animate, delay_ms, indent=indent)
        await writer.feed(reply)
        await writer.finish()
    else:
        print(reply)


async def run_oneshot(
    cfg: dict,
    prompt: str,
    files: list[Path],
    model: str | None,
    verbose: bool = False,
    stream: bool = True,
) -> int:
    """Run a single prompt and print the response."""
    if model == "auto":
        model = resolve_auto_model(prompt, cfg, agent=False, has_files=bool(files))
    _dbg.debug("run_oneshot: model=%s stream=%s files=%d prompt_len=%d", model, stream, len(files), len(prompt))
    client = await create_client(cfg, verbose=verbose, auto_refresh=False)
    try:
        for attempt in range(2):
            _patch_skip_extra_rpcs(client)
            try:
                if stream:
                    stream_imgs: list = []
                    await print_stream(
                        client.generate_content_stream(
                            prompt, files=files or None, model=model, current_retry=1
                        ),
                        cfg=cfg,
                        out_images=stream_imgs,
                    )
                    await save_response_images(stream_imgs, cfg)
                else:
                    response = await client.generate_content(
                        prompt,
                        files=files or None,
                        model=model,
                        current_retry=1,
                    )
                    await render_reply(response.text or "", cfg=cfg)
                    await save_response_images(getattr(response, "images", None) or [], cfg)
                _dbg.debug("run_oneshot: completed (attempt=%d)", attempt + 1)
                return 0
            except Exception as exc:
                _dbg.warning("run_oneshot: attempt=%d failed (%s)", attempt + 1, exc)
                acct_unauth = (
                    getattr(getattr(client, "account_status", None), "name", "")
                    == "UNAUTHENTICATED"
                )
                if attempt == 0 and (getattr(client, "_from_cache", False) or acct_unauth):
                    invalidate_session_cache()
                    try:
                        await client.close()
                    except Exception:
                        pass
                    if acct_unauth:
                        import_from_browser("auto", quiet=True)
                        cfg = load_config()
                    client = await create_client(
                        cfg,
                        verbose=verbose,
                        auto_refresh=acct_unauth,
                        _allow_brave_retry=not acct_unauth,
                        use_cache=False,
                    )
                    continue
                _dbg.exception("run_oneshot: fatal error")
                raise
    finally:
        await client.close()
    return 0


def print_repl_header(
    label: str, agent: bool = False, perm_mode: str = "ask", plan_mode: bool = False
) -> None:
    """Print compact agy-style REPL header."""
    role = "plan" if plan_mode else ("agent" if agent else "chat")
    mode = f"{label} · {role} · {perm_mode}"
    print(
        f"{style('gem', tcolor('accent_bold'))} {style(f'({mode})', tcolor('accent'))} "
        f"{style('· /help · /settings · Ctrl+O expand · @file', tcolor('muted'))}"
    )


def format_usage_report(usage_info: dict | None, quotas: dict | None = None) -> str:
    """Format Gemini Web quota/usage buckets into a compact terminal report."""
    data = usage_info if isinstance(usage_info, dict) and usage_info else {}
    if not data and isinstance(quotas, dict):
        inner = quotas.get("usage_info")
        data = inner if isinstance(inner, dict) else quotas
    if not data:
        return style("● Quota info unavailable on this session.", tcolor("warn"))

    tier = data.get("tier") if isinstance(data.get("tier"), dict) else {}
    tier_lbl = tier.get("label") or str(tier.get("id") or "Unknown")
    overage = "on" if data.get("use_overage_ai_credits") else "off"
    lines = [
        f"{style('●', tcolor('bullet_ok'))} {style('Gemini Web Quota', '1')} "
        f"{style(f'(tier: {tier_lbl} · overage credits: {overage})', tcolor('muted'))}"
    ]

    for key, val in data.items():
        if key in ("tier", "use_overage_ai_credits") or not isinstance(val, dict):
            continue
        win = val.get("window")
        name = key if (not win or win == "unknown") else str(win)
        pct = float(val.get("usage_percentage", 0) or 0)
        pct_clamped = max(0.0, min(100.0, pct))
        filled = int(round(pct_clamped / 10.0))
        bar = "█" * filled + "░" * (10 - filled)
        rem = val.get("remaining_credits")
        rem_str = f"{rem:,} credits left" if isinstance(rem, int) else (f"{rem} left" if rem is not None else "")
        reset_at = val.get("reset_at")
        reset_str = ""
        if isinstance(reset_at, str) and reset_at:
            reset_str = f" · resets {reset_at[:16].replace('T', ' ')}"
        color_code = tcolor("bullet_err") if pct >= 85 else (tcolor("warn") if pct >= 60 else tcolor("bullet_ok"))
        meta = f" · {rem_str}" if rem_str else ""
        lines.append(
            f"  {name:<10} [{style(bar, color_code)}] {pct:g}% used{style(meta + reset_str, tcolor('muted'))}"
        )
    return "\n".join(lines)


def print_repl_help(cfg: dict) -> None:
    """Print interactive slash commands."""
    aliases = ", ".join(sorted(merged_aliases(cfg).keys()))
    themes = ", ".join(THEMES.keys())
    print(
        f"{style('Commands:', '1')}\n"
        f"  /new            Start a fresh chat\n"
        f"  /model [name]   Show or switch model ({aliases})\n"
        f"  /mode [name]    Cycle or set permission mode (Shift+Tab)\n"
        f"  /plan           Toggle read-only plan mode\n"
        f"  /settings       Open interactive settings menu\n"
        f"  /theme [name]   Switch color theme ({themes})\n"
        f"  /diff           Show git status and diff in current directory\n"
        f"  /context        Show active session context & rules summary\n"
        f"  /usage          Show Gemini Web quota & credit usage\n"
        f"  /init           Create a starter GEMINI.md in current directory\n"
        f"  /compact        Summarize conversation and reset context\n"
        f"  /sessions       List recent saved sessions\n"
        f"  /resume [id]    Resume a gem session from dropdown (alias: \\rsume)\n"
        f"  /agy-resume     Resume an agy CLI chat from dropdown (alias: \\agy-rsume)\n"
        f"  /file <path>    Attach file (or write @path in prompt)\n"
        f"  /files [clear]  List or clear queued attachments\n"
        f"  /paste          Attach image from X11 clipboard (Ctrl+V)\n"
        f"  /compare [m..]  Query multiple models in parallel (alias: /multi)\n"
        f"  /cd <dir>       Change working directory\n"
        f"  /thoughts       Show last thoughts (or /thoughts on|off)\n"
        f"  /expand         Expand last tool output (hotkey: Ctrl+O)\n"
        f"  /agent          Toggle tool-execution agent loop\n"
        f"  /yolo           Toggle yolo auto-approve mode\n"
        f"  /copy           Copy last reply via xclip\n"
        f"  /watch <int> <p> Schedule or stop same-chat watcher (e.g. /watch 10m check wa, /watch off)\n"
        f"  /clear          Clear screen\n"
        f"  !<cmd>          Run a shell command directly without sending to Gemini\n"
        f"  ? / /help       Show this help\n"
        f"  /quit           Exit (or Ctrl+D)"
    )


COMMAND_DESCS: dict[str, str] = {
    "/resume": "Resume gem chat (dropdown)",
    "/agy-resume": "Resume agy CLI chat (dropdown)",
    "\\rsume": "Resume gem chat (dropdown)",
    "\\agy-rsume": "Resume agy CLI chat (dropdown)",
    "/settings": "Interactive settings menu",
    "/model": "Switch model (helium, neon, lite)",
    "/mode": "Cycle permission mode (Shift+Tab)",
    "/theme": "Switch color theme",
    "/plan": "Toggle read-only plan mode",
    "/diff": "Show git status & diff",
    "/context": "Show session context summary",
    "/usage": "Show Gemini Web quota & usage",
    "/init": "Create starter GEMINI.md",
    "/compact": "Compact conversation",
    "/expand": "Expand last tool output (Ctrl+O)",
    "/sessions": "List saved gem sessions",
    "/file": "Attach file",
    "/files": "List or clear queued files",
    "/paste": "Attach clipboard image (Ctrl+V)",
    "/compare": "Query multiple models in parallel",
    "/multi": "Alias for /compare",
    "/cd": "Change directory",
    "/thoughts": "Show last thoughts",
    "/agent": "Toggle agent loop",
    "/yolo": "Toggle yolo auto-approve",
    "/copy": "Copy last reply",
    "/watch": "Schedule/stop same-chat watcher (<int> <prompt> | off)",
    "/clear": "Clear screen",
    "/help": "Show help",
    "/quit": "Exit gem",
}


def _command_suggestions(buf: str, cfg: dict) -> list[tuple[str, str]]:
    """Return live (completion_text, description) suggestions for / or \\ input."""
    stripped = buf.lstrip()
    if not stripped or "\n" in stripped:
        return []
    prefix_char = stripped[0]
    if prefix_char not in ("/", "\\"):
        return []

    lower = stripped.lower()
    if " " in stripped:
        cmd_part, arg_part = stripped.split(" ", 1)
        cmd_norm = "/" + cmd_part[1:].lower()
        arg_low = arg_part.lower()
        if cmd_norm == "/model":
            out = []
            for alias in sorted(merged_aliases(cfg).keys()):
                if alias.startswith(arg_low):
                    lbl = model_label(resolve_model_arg(alias, cfg), cfg)
                    out.append((f"{cmd_part} {alias}", lbl))
            return out[:6]
        if cmd_norm == "/mode":
            return [
                (f"{cmd_part} {m}", "permission mode")
                for m in PERMISSION_MODES
                if m.startswith(arg_low)
            ][:6]
        if cmd_norm == "/theme":
            return [
                (f"{cmd_part} {t}", "color theme")
                for t in sorted(THEMES.keys())
                if t.startswith(arg_low)
            ][:6]
        return []

    candidates: list[tuple[str, str]] = []
    if prefix_char == "\\":
        for alias in ("\\rsume", "\\agy-rsume"):
            if alias.startswith(lower):
                candidates.append((alias, COMMAND_DESCS.get(alias, "")))
        for cmd in REPL_COMMANDS:
            bs = "\\" + cmd[1:]
            if bs.startswith(lower):
                candidates.append((bs, COMMAND_DESCS.get(cmd, "")))
    else:
        for cmd in REPL_COMMANDS:
            if cmd.startswith(lower):
                candidates.append((cmd, COMMAND_DESCS.get(cmd, "")))
    return candidates[:6]


def _load_prompt_history() -> list[str]:
    """Load saved REPL prompt history from HISTORY_PATH."""
    if not HISTORY_PATH.exists():
        return []
    try:
        lines = HISTORY_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
        return [ln for ln in lines if ln.strip()][-500:]
    except OSError:
        return []


def _save_prompt_history(history: list[str]) -> None:
    """Persist REPL prompt history to HISTORY_PATH with 0600 permissions."""
    try:
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        HISTORY_PATH.write_text("\n".join(history[-500:]) + "\n", encoding="utf-8")
        os.chmod(HISTORY_PATH, 0o600)
    except OSError:
        pass


def read_repl_input(
    perm_mode: str,
    agent_mode: bool,
    plan_mode: bool,
    model_lbl: str,
    cwd: str,
    cfg: dict | None = None,
    history: list[str] | None = None,
    on_cycle_mode=None,
    on_toggle_expand=None,
    on_resize_redraw=None,
    on_paste=None,
    elicit_options: list[dict[str, str]] | None = None,
    elicit_message: str = "",
) -> str:
    """Read prompt with live / and \\ suggestion dropdown, Ctrl+O, Shift+Tab, and SIGWINCH."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        line = sys.stdin.readline()
        if not line:
            raise EOFError
        return line.strip()

    conf = cfg or {}
    hist = history if history is not None else []
    has_color = use_color(sys.stdout)
    rec = sys.stdout if isinstance(sys.stdout, _ReplScreenLog) else None
    rec_was_paused = rec.paused if rec is not None else False
    if rec is not None:
        rec.paused = True
    print_divider()

    lines: list[str] = []
    buf = ""
    cur = 0
    hist_idx = len(hist)
    draft = ""
    sug_idx = 0
    prev_below = 0
    prev_cur_row = 0
    last_w = term_width()
    pasted_blocks: dict[str, str] = {}
    collapse_chars = int(conf.get("paste_collapse_chars", 100))

    def _insert_paste(raw_text: str) -> None:
        nonlocal buf, cur, sug_idx
        text = (raw_text or "").replace("\r\n", "\n").replace("\r", "\n")
        if not text:
            return
        if len(text) > collapse_chars or "\n" in text:
            idx = len(pasted_blocks) + 1
            n_lines = text.count("\n") + 1
            token = (
                f"[Pasted text #{idx} · {n_lines} lines, {len(text)} chars]"
                if n_lines > 1
                else f"[Pasted text #{idx} · {len(text)} chars]"
            )
            pasted_blocks[token] = text
            buf = buf[:cur] + token + buf[cur:]
            cur += len(token)
        else:
            buf = buf[:cur] + text + buf[cur:]
            cur += len(text)
        sug_idx = 0

    def _status_line_str() -> str:
        role = "plan" if plan_mode else ("agent" if agent_mode else "chat")
        cwd_s = short_cwd(cwd)
        plain = f"{perm_mode} · {role} · {model_lbl} · {cwd_s}"
        mode_key = {
            "yolo": "mode_yolo",
            "accept-edits": "mode_accept",
            "ask": "mode_ask",
        }.get(perm_mode, "mode_ask")
        sep = style(" · ", tcolor("muted"))
        styled = (
            f"{style(perm_mode, tcolor(mode_key))}{sep}"
            f"{style(role, tcolor('bullet_warn') if plan_mode else tcolor('muted'))}{sep}"
            f"{style(model_lbl, tcolor('model'))}{sep}"
            f"{style(cwd_s, tcolor('muted'))}"
        )
        pad = " " * max(0, term_width() - len(plain))
        return f"{pad}{styled}"

    def _draw() -> None:
        nonlocal prev_below, sug_idx, prev_cur_row
        width = max(1, term_width())
        sugs = _command_suggestions(buf, conf) if not lines else []
        active_menu_len = len(sugs) if sugs else (len(elicit_options) if (elicit_options and not buf and not lines) else 0)
        if active_menu_len:
            sug_idx = max(0, min(sug_idx, active_menu_len - 1))
        else:
            sug_idx = 0

        prefix_plain = "> " if not lines else "  ... "
        prefix_styled = (
            style("> ", tcolor("prompt_gt")) if not lines else style("  ... ", tcolor("muted"))
        )

        out: list[str] = ["\033[?2026h"]
        if prev_cur_row > 0:
            out.append(f"\033[{prev_cur_row}A")
        out.append("\r")
        total_chars = len(prefix_plain) + len(buf)
        if total_chars > 0 and total_chars % width == 0:
            out.append(f"{prefix_styled}{buf}\r\n\033[K")
        else:
            out.append(f"{prefix_styled}{buf}\033[K")

        below_lines: list[str] = []
        menu_items: list[tuple[str, str]] = list(sugs)
        if not menu_items and elicit_options and not buf and not lines:
            if elicit_message:
                below_lines.append(f"  {style(elicit_message, tcolor('accent'))}")
            menu_items = [(f"[{i}] {opt['label']}", "") for i, opt in enumerate(elicit_options, 1)]

        if menu_items:
            col_w = 16 if sugs else min(max(24, width - 8), max(len(t) for t, _ in menu_items) + 2)
            for idx, (cmd_txt, desc) in enumerate(menu_items):
                if idx == sug_idx:
                    row = f"  ▸ {cmd_txt:<{col_w}} {desc}".rstrip()
                    pad = " " * max(0, width - len(row))
                    below_lines.append(f"\033[{tcolor('sel_bg')}m{row}{pad}\033[0m")
                else:
                    below_lines.append(
                        f"    {style(f'{cmd_txt:<{col_w}}', tcolor('accent'))} {style(desc, tcolor('muted'))}".rstrip()
                    )
        if has_color:
            below_lines.append(style("─" * width, tcolor("divider")))
            below_lines.append(_status_line_str())

        for bl in below_lines:
            out.append(f"\r\n{bl}\033[K")
        out.append("\033[J")
        prev_below = len(below_lines)

        prompt_rows = (total_chars // width) + 1
        cur_pos = len(prefix_plain) + cur
        cur_row = cur_pos // width
        cur_col = cur_pos % width
        prev_cur_row = cur_row

        up = len(below_lines) + max(0, prompt_rows - 1 - cur_row)
        if up > 0:
            out.append(f"\033[{up}A")
        out.append("\r")
        if cur_col > 0:
            out.append(f"\033[{cur_col}C")
        out.append("\033[?2026l")
        sys.stdout.write("".join(out))
        sys.stdout.flush()

    fd = sys.stdin.fileno()
    old_tty = None
    new_tty = None
    prev_winch = None
    resize_r: int | None = None
    resize_w: int | None = None
    if not _IS_WIN:
        old_tty = termios.tcgetattr(fd)
        new_tty = termios.tcgetattr(fd)
        new_tty[3] &= ~(termios.ICANON | termios.ECHO | termios.IEXTEN)
        new_tty[6][termios.VMIN] = 1
        new_tty[6][termios.VTIME] = 0

        resize_r, resize_w = os.pipe()
        os.set_blocking(resize_r, False)
        os.set_blocking(resize_w, False)
        if hasattr(signal, "SIGWINCH") and threading.current_thread() is threading.main_thread():
            def _on_resize(_signum, _frame) -> None:
                try:
                    os.write(resize_w, b"w")
                except OSError:
                    pass

            prev_winch = signal.getsignal(signal.SIGWINCH)
            signal.signal(signal.SIGWINCH, _on_resize)

    def _clear_below() -> None:
        sys.stdout.write("\r\n\033[J\033[1A\r")
        sys.stdout.flush()

    expanded_rows = 0
    try:
        if not _IS_WIN:
            termios.tcsetattr(fd, termios.TCSADRAIN, new_tty)
        sys.stdout.write("\033[?2004h")
        sys.stdout.flush()
        _draw()
        while True:
            key = _read_key(fd, resize_fd=resize_r)
            if key == "RESIZE":
                new_w = term_width()
                if new_w != last_w:
                    last_w = new_w
                    expanded_rows = 0
                    prev_below = 0
                    prev_cur_row = 0
                    if on_resize_redraw is not None:
                        sys.stdout.write("\033[?2026h\033[2J\033[3J\033[H")
                        on_resize_redraw()
                        if has_color:
                            sys.stdout.write(style("─" * new_w, tcolor("divider")) + "\r\n")
                        sys.stdout.write("\033[?2026l")
                        sys.stdout.flush()
                    else:
                        sys.stdout.write("\033[?2026h\r\n\033[J\033[1A\r\033[2K")
                        if has_color:
                            sys.stdout.write(
                                f"\033[1A\r\033[2K{style('─' * new_w, tcolor('divider'))}\r\n"
                            )
                        sys.stdout.write("\033[?2026l")
                    _draw()
                continue
            sugs = _command_suggestions(buf, conf) if not lines else []
            menu_len = len(sugs) if sugs else (len(elicit_options) if (elicit_options and not buf and not lines) else 0)

            if key.startswith("\x00PASTE:"):
                _insert_paste(key[7:])
                _draw()
                continue
            if key == "\x16":  # Ctrl+V -> paste clipboard image or text
                if on_paste is not None:
                    img_path = on_paste()
                    if img_path is not None:
                        _clear_below()
                        sys.stdout.write(
                            f"\r\033[2K{style('●', tcolor('bullet_ok'))} "
                            f"{style(f'Attached clipboard image ({img_path.name})', tcolor('accent'))}\r\n"
                        )
                        _draw()
                        continue
                clip_txt = paste_clipboard_text()
                if clip_txt:
                    _insert_paste(clip_txt)
                    _draw()
                continue
            if key == "\x0f":  # Ctrl+O -> live expand/collapse without submitting
                if on_toggle_expand is not None:
                    _clear_below()
                    if expanded_rows > 0:
                        sys.stdout.write(f"\033[{expanded_rows}A\r\033[J")
                        sys.stdout.flush()
                        expanded_rows = 0
                        on_toggle_expand(inline=True)
                    else:
                        sys.stdout.write("\r\033[2K")
                        res = on_toggle_expand(inline=True)
                        if isinstance(res, tuple) and len(res) == 2:
                            is_exp, exp_lines = res
                            w = max(1, term_width())
                            rows = 0
                            for ln in exp_lines:
                                sys.stdout.write(f"{ln}\r\n")
                                vlen = len(re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", ln))
                                rows += max(1, (vlen + w - 1) // w)
                            sys.stdout.flush()
                            if is_exp:
                                expanded_rows = rows
                    _draw()
                continue
            if key == "SHIFT_TAB":
                if on_cycle_mode is not None:
                    perm_mode = on_cycle_mode()
                _draw()
                continue
            if key == "\x04":  # Ctrl+D
                if not buf and not lines:
                    _clear_below()
                    raise EOFError
                if cur < len(buf):
                    buf = buf[:cur] + buf[cur + 1 :]
                _draw()
                continue
            if key == "\x03":  # Ctrl+C
                _clear_below()
                raise KeyboardInterrupt
            if key == "\t":
                if sugs:
                    chosen_cmd = sugs[sug_idx][0]
                    if chosen_cmd in ("/model", "/mode", "/theme", "/cd", "/file", "\\model", "\\mode", "\\theme", "\\cd", "\\file"):
                        buf = chosen_cmd + " "
                    else:
                        buf = chosen_cmd
                    cur = len(buf)
                _draw()
                continue
            if key in ("\r", "\n"):
                _clear_below()
                if buf.endswith("\\"):
                    lines.append(buf[:-1])
                    sys.stdout.write("\r\n")
                    buf = ""
                    cur = 0
                    _draw()
                    continue
                if sugs and buf.strip() in ("/", "\\"):
                    buf = sugs[sug_idx][0]
                elif not buf and not lines and elicit_options and 0 <= sug_idx < len(elicit_options):
                    buf = elicit_options[sug_idx]["query"]
                lines.append(buf)
                break
            if key == "UP":
                if menu_len:
                    sug_idx = (sug_idx - 1) % menu_len
                elif hist and hist_idx > 0:
                    if hist_idx == len(hist):
                        draft = buf
                    hist_idx -= 1
                    buf = hist[hist_idx]
                    cur = len(buf)
                _draw()
                continue
            if key == "DOWN":
                if menu_len:
                    sug_idx = (sug_idx + 1) % menu_len
                elif hist_idx < len(hist):
                    hist_idx += 1
                    buf = draft if hist_idx == len(hist) else hist[hist_idx]
                    cur = len(buf)
                _draw()
                continue
            if key == "LEFT":
                cur = max(0, cur - 1)
                _draw()
                continue
            if key == "RIGHT":
                cur = min(len(buf), cur + 1)
                _draw()
                continue
            if key in ("HOME", "\x01"):
                cur = 0
                _draw()
                continue
            if key in ("END", "\x05"):
                cur = len(buf)
                _draw()
                continue
            if key in ("\x7f", "\x08"):  # Backspace
                if cur > 0:
                    removed_tok = False
                    for tok in pasted_blocks:
                        if buf[:cur].endswith(tok):
                            buf = buf[: cur - len(tok)] + buf[cur:]
                            cur -= len(tok)
                            removed_tok = True
                            break
                    if not removed_tok:
                        buf = buf[: cur - 1] + buf[cur:]
                        cur -= 1
                _draw()
                continue
            if key == "DEL":
                if cur < len(buf):
                    buf = buf[:cur] + buf[cur + 1 :]
                _draw()
                continue
            if key == "\x15":  # Ctrl+U
                buf = buf[cur:]
                cur = 0
                _draw()
                continue
            if key == "\x17":  # Ctrl+W
                left = buf[:cur].rstrip()
                sp = left.rfind(" ")
                cut = 0 if sp == -1 else sp + 1
                buf = buf[:cut] + buf[cur:]
                cur = cut
                _draw()
                continue
            if len(key) == 1 and ord(key) >= 32:
                buf = buf[:cur] + key + buf[cur:]
                cur += 1
                sug_idx = 0
                _draw()
    finally:
        sys.stdout.write("\033[?2004l")
        sys.stdout.flush()
        if not _IS_WIN and old_tty is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_tty)
        if prev_winch is not None and hasattr(signal, "SIGWINCH"):
            signal.signal(signal.SIGWINCH, prev_winch)
        for pfd in (resize_r, resize_w):
            if pfd is not None:
                try:
                    os.close(pfd)
                except OSError:
                    pass
        if rec is not None:
            rec.paused = rec_was_paused

    display_lines = list(lines)
    raw_joined = "\n".join(lines).strip()
    joined = raw_joined
    for tok, full_txt in pasted_blocks.items():
        if tok in joined:
            joined = joined.replace(tok, full_txt)
    if has_color and joined:
        if rec is not None and not rec.paused:
            rec.entries.append(("line", style("─" * term_width(), tcolor("divider"))))
        cols = term_width()
        visual_rows = 0
        for idx, raw_line in enumerate(display_lines):
            p_len = 2 if idx == 0 else 6
            visual_rows += max(1, (p_len + len(raw_line) + cols - 1) // cols)
        if visual_rows > 1:
            sys.stdout.write(f"\033[{visual_rows - 1}A")
        sys.stdout.write("\r\033[J")
        print_sent_prompt(display_lines)
        print_divider()
    else:
        sys.stdout.write("\r\n")
        if has_color:
            if rec is not None and not rec.paused:
                rec.entries.append(("line", style("─" * term_width(), tcolor("divider"))))
            print_divider()
    if joined and "\n" not in joined and len(joined) <= 500 and (not hist or hist[-1] != joined):
        hist.append(joined)
        _save_prompt_history(hist)
    return joined


def _read_key_win() -> str:
    """Read one keypress on Windows console using msvcrt."""
    import msvcrt

    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):
        c2 = msvcrt.getwch()
        return {
            "H": "UP",
            "P": "DOWN",
            "M": "RIGHT",
            "K": "LEFT",
            "G": "HOME",
            "O": "END",
        }.get(c2, "")
    if ch == "\x1b":
        return "ESC"
    if ch == "\x08":
        return "\x7f"
    return ch


def _read_key(fd: int, resize_fd: int | None = None) -> str:
    """Read one keypress (including UTF-8, arrows, Shift+Tab, Home/End, Esc) or RESIZE."""
    if _IS_WIN:
        return _read_key_win()
    import select

    if resize_fd is not None:
        while True:
            try:
                r, _, _ = select.select([fd, resize_fd], [], [])
            except InterruptedError:
                continue
            if resize_fd in r:
                try:
                    os.read(resize_fd, 4096)
                except OSError:
                    pass
                while True:
                    try:
                        r2, _, _ = select.select([resize_fd], [], [], 0.025)
                    except InterruptedError:
                        continue
                    if not r2:
                        break
                    try:
                        os.read(resize_fd, 4096)
                    except OSError:
                        pass
                return "RESIZE"
            if fd in r:
                break
    b0 = os.read(fd, 1)
    if not b0:
        return ""
    if b0 != b"\x1b":
        lead = b0[0]
        if lead >= 0xC0:
            need = 1 if lead < 0xE0 else (2 if lead < 0xF0 else 3)
            b0 += os.read(fd, need)
        return b0.decode("utf-8", errors="replace")
    import select

    rlist, _, _ = select.select([fd], [], [], 0.03)
    if not rlist:
        return "ESC"
    c1 = os.read(fd, 1).decode("utf-8", errors="replace")
    if c1 != "[":
        return "ESC"
    c2 = os.read(fd, 1).decode("utf-8", errors="replace")
    if c2 == "A":
        return "UP"
    if c2 == "B":
        return "DOWN"
    if c2 == "C":
        return "RIGHT"
    if c2 == "D":
        return "LEFT"
    if c2 == "Z":
        return "SHIFT_TAB"
    if c2 == "H":
        return "HOME"
    if c2 == "F":
        return "END"
    if c2 == "2":
        seq = ""
        for _ in range(3):
            r_seq, _, _ = select.select([fd], [], [], 0.03)
            if not r_seq:
                break
            ch = os.read(fd, 1).decode("utf-8", errors="replace")
            seq += ch
            if ch == "~":
                break
        if seq == "00~":
            buf_b = bytearray()
            while True:
                r_p, _, _ = select.select([fd], [], [], 0.5)
                if not r_p:
                    break
                chunk = os.read(fd, 1)
                if not chunk:
                    break
                buf_b.extend(chunk)
                if buf_b.endswith(b"\x1b[201~"):
                    del buf_b[-6:]
                    break
            pasted = buf_b.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
            return "\x00PASTE:" + pasted
        return "ESC"
    if c2 in ("1", "3", "4"):
        c3 = os.read(fd, 1).decode("utf-8", errors="replace")
        if c3 == "~":
            return {"1": "HOME", "3": "DEL", "4": "END"}.get(c2, "ESC")
    return "ESC"


def run_settings_menu(
    cfg: dict,
    current_model: str | None,
    perm_mode: str,
    agent_mode: bool,
    plan_mode: bool,
) -> tuple[str | None, str, bool, bool]:
    """Interactive arrow-navigable settings menu (saved to config.json on close)."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("Settings require an interactive TTY.")
        return current_model, perm_mode, agent_mode, plan_mode

    theme_names = list(THEMES.keys())
    model_choices: list[str | None] = [None]
    for alias in ("lite", "flash", "pro"):
        resolved = resolve_model_arg(alias, cfg)
        if resolved not in model_choices:
            model_choices.append(resolved)
    for alias in sorted(merged_aliases(cfg).keys()):
        resolved = resolve_model_arg(alias, cfg)
        if resolved not in model_choices:
            model_choices.append(resolved)

    items = [
        ("theme", "Theme"),
        ("model", "Model"),
        ("perm_mode", "Permission mode"),
        ("agent_mode", "Agent mode"),
        ("plan_mode", "Plan mode (read-only)"),
        ("show_thoughts_preview", "Thoughts preview"),
        ("typing_animation", "Typing animation"),
        ("stream", "Stream responses"),
        ("load_gemini_md", "Load GEMINI.md"),
    ]

    def _get_val(key: str) -> str:
        if key == "theme":
            return ACTIVE_THEME
        if key == "model":
            return model_label(current_model, cfg)
        if key == "perm_mode":
            return perm_mode
        if key == "agent_mode":
            return "ON" if agent_mode else "OFF"
        if key == "plan_mode":
            return "ON" if plan_mode else "OFF"
        return "ON" if bool(cfg.get(key, DEFAULT_CONFIG.get(key, False))) else "OFF"

    def _cycle(key: str, step: int = 1) -> None:
        nonlocal current_model, perm_mode, agent_mode, plan_mode
        if key == "theme":
            idx = theme_names.index(ACTIVE_THEME) if ACTIVE_THEME in theme_names else 0
            chosen = theme_names[(idx + step) % len(theme_names)]
            set_theme(chosen)
            cfg["theme"] = chosen
        elif key == "model":
            idx = model_choices.index(current_model) if current_model in model_choices else 0
            current_model = model_choices[(idx + step) % len(model_choices)]
            cfg["default_model"] = current_model or "unspecified"
        elif key == "perm_mode":
            idx = PERMISSION_MODES.index(perm_mode) if perm_mode in PERMISSION_MODES else 0
            perm_mode = PERMISSION_MODES[(idx + step) % len(PERMISSION_MODES)]
            cfg["permission_mode"] = perm_mode
        elif key == "agent_mode":
            agent_mode = not agent_mode
            cfg["agent_default"] = agent_mode
        elif key == "plan_mode":
            plan_mode = not plan_mode
        else:
            cfg[key] = not bool(cfg.get(key, DEFAULT_CONFIG.get(key, False)))

    cursor = 0
    total_lines = len(items) + 4

    def _render(redraw: bool) -> None:
        width = term_width()
        buf: list[str] = ["\033[?2026h"]
        if redraw:
            buf.append(f"\033[{total_lines}A\r")
        div = style("─" * width, tcolor("divider"))
        header = (
            f"{style('Settings', tcolor('heading'))}  "
            f"{style('↑/↓ navigate · ←/→/Enter change · Esc/q save & close', tcolor('muted'))}"
        )
        buf.append(f"\r{div}\033[K\r\n")
        buf.append(f"\r{header}\033[K\r\n")
        for idx, (key, label) in enumerate(items):
            val = _get_val(key)
            if idx == cursor:
                row = f"  ▸ {label:<24} {val}"
                pad = " " * max(0, width - len(row))
                buf.append(f"\r\033[{tcolor('sel_bg')}m{row}{pad}\033[0m\033[K\r\n")
            else:
                val_c = tcolor("bullet_ok") if val == "ON" else tcolor("accent")
                buf.append(
                    f"\r    {style(f'{label:<24}', tcolor('muted'))} {style(val, val_c)}\033[K\r\n"
                )
        footer = style("  Changes auto-save to ~/.config/gemini-web/config.json", tcolor("muted"))
        buf.append(f"\r{div}\033[K\r\n")
        buf.append(f"\r{footer}\033[K\r\n")
        buf.append("\033[?2026l")
        sys.stdout.write("".join(buf))
        sys.stdout.flush()

    fd = sys.stdin.fileno()
    old_tty = None
    if not _IS_WIN:
        old_tty = termios.tcgetattr(fd)
        new_tty = termios.tcgetattr(fd)
        new_tty[3] &= ~(termios.ICANON | termios.ECHO)
        new_tty[6][termios.VMIN] = 1
        new_tty[6][termios.VTIME] = 0
    sys.stdout.write("\033[?25l")
    sys.stdout.flush()
    try:
        if not _IS_WIN:
            termios.tcsetattr(fd, termios.TCSADRAIN, new_tty)
        _render(redraw=False)
        while True:
            key = _read_key(fd)
            if key in ("ESC", "q", "Q", "\x03", "\x04"):
                break
            if key in ("UP", "k", "K"):
                cursor = (cursor - 1) % len(items)
            elif key in ("DOWN", "j", "J"):
                cursor = (cursor + 1) % len(items)
            elif key in ("RIGHT", " ", "\r", "\n", "l", "L"):
                _cycle(items[cursor][0], 1)
            elif key in ("LEFT", "h", "H"):
                _cycle(items[cursor][0], -1)
            else:
                continue
            _render(redraw=True)
    finally:
        sys.stdout.write("\033[?2004l")
        sys.stdout.flush()
        if not _IS_WIN and old_tty is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_tty)
        sys.stdout.write(f"\033[{total_lines}A\r\033[J\033[?25h")
        sys.stdout.flush()

    save_config(cfg)
    print(
        f"{style('●', tcolor('bullet_ok'))} "
        f"{style('Settings saved', tcolor('muted'))} "
        f"({style(ACTIVE_THEME, tcolor('accent'))} · "
        f"{style(model_label(current_model, cfg), tcolor('model'))} · "
        f"{style(perm_mode, tcolor('mode_accept' if perm_mode == 'accept-edits' else 'mode_ask'))})"
    )
    return current_model, perm_mode, agent_mode, plan_mode


def run_picker_menu(title: str, rows: list[tuple[str, str]]) -> int | None:
    """Render a flicker-free inline dropdown picker and return selected index or None."""
    if not rows:
        return None
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return 0

    visible_max = min(len(rows), 10)
    cursor = 0
    offset = 0
    total_lines = visible_max + 3

    def _render(redraw: bool) -> None:
        nonlocal offset
        if cursor < offset:
            offset = cursor
        elif cursor >= offset + visible_max:
            offset = cursor - visible_max + 1

        width = term_width()
        buf: list[str] = ["\033[?2026h"]
        if redraw:
            buf.append(f"\033[{total_lines}A\r")
        div = style("─" * width, tcolor("divider"))
        header = (
            f"{style(title, tcolor('heading'))}  "
            f"{style('↑/↓ navigate · Enter resume · Esc/q cancel', tcolor('muted'))}"
        )
        buf.append(f"\r{div}\033[K\r\n")
        buf.append(f"\r{header}\033[K\r\n")
        for idx in range(offset, offset + visible_max):
            label, meta = rows[idx]
            max_lbl = max(16, width - len(meta) - 8)
            short_lbl = label if len(label) <= max_lbl else label[: max_lbl - 1] + "…"
            if idx == cursor:
                line_txt = f"  ▸ {short_lbl}  {meta}"
                pad = " " * max(0, width - len(line_txt))
                buf.append(f"\r\033[{tcolor('sel_bg')}m{line_txt}{pad}\033[0m\033[K\r\n")
            else:
                buf.append(
                    f"\r    {short_lbl}  {style(meta, tcolor('muted'))}\033[K\r\n"
                )
        buf.append(f"\r{div}\033[K\r\n")
        buf.append("\033[?2026l")
        sys.stdout.write("".join(buf))
        sys.stdout.flush()

    fd = sys.stdin.fileno()
    old_tty = None
    if not _IS_WIN:
        old_tty = termios.tcgetattr(fd)
        new_tty = termios.tcgetattr(fd)
        new_tty[3] &= ~(termios.ICANON | termios.ECHO)
        new_tty[6][termios.VMIN] = 1
        new_tty[6][termios.VTIME] = 0
    sys.stdout.write("\033[?25l")
    sys.stdout.flush()
    chosen: int | None = None
    try:
        if not _IS_WIN:
            termios.tcsetattr(fd, termios.TCSADRAIN, new_tty)
        _render(redraw=False)
        while True:
            key = _read_key(fd)
            if key in ("ESC", "q", "Q", "\x03", "\x04"):
                break
            if key in ("UP", "k", "K"):
                cursor = (cursor - 1) % len(rows)
            elif key in ("DOWN", "j", "J"):
                cursor = (cursor + 1) % len(rows)
            elif key in ("\r", "\n"):
                chosen = cursor
                break
            else:
                continue
            _render(redraw=True)
    finally:
        sys.stdout.write("\033[?2004l")
        sys.stdout.flush()
        if not _IS_WIN and old_tty is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_tty)
        sys.stdout.write(f"\033[{total_lines}A\r\033[J\033[?25h")
        sys.stdout.flush()
    return chosen


def copy_to_clipboard(text: str) -> None:
    """Copy text to the system clipboard."""
    if not text:
        print(style("Nothing to copy yet.", "2"))
        return
    if _IS_WIN:
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if ps:
            subprocess.run(
                [ps, "-NoProfile", "-Command", "Set-Clipboard -Value ([Console]::In.ReadToEnd())"],
                input=text,
                text=True,
                check=True,
            )
            return
        if shutil.which("clip"):
            subprocess.run(["clip"], input=text, text=True, check=True)
            return
        print(style("No clipboard utility found (powershell/clip).", "31"), file=sys.stderr)
        return
    if sys.platform == "darwin" and shutil.which("pbcopy"):
        subprocess.run(["pbcopy"], input=text, text=True, check=True)
        return
    if shutil.which("xclip"):
        subprocess.run(["xclip", "-selection", "clipboard"], input=text, text=True, check=True)
        return
    if shutil.which("wl-copy"):
        subprocess.run(["wl-copy"], input=text, text=True, check=True)
        return
    print(style("No clipboard utility found (install xclip or wl-clipboard).", "31"), file=sys.stderr)


def get_media_dir(cfg: dict | None = None) -> Path:
    """Return directory for pasted/generated media (defaults under ~/.cache -> E:)."""
    raw = str((cfg or {}).get("media_dir") or "").strip()
    path = Path(raw).expanduser() if raw else (Path.home() / ".cache" / "gemini-web" / "media")
    path.mkdir(parents=True, exist_ok=True)
    return path


def paste_clipboard_image(cfg: dict | None = None) -> Path | None:
    """Save a clipboard image (png/jpeg/webp) to media_dir and return its Path, or None."""
    if _IS_WIN:
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if not ps:
            return None
        out = get_media_dir(cfg) / f"paste_{int(time.time() * 1000)}.png"
        ps_cmd = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$img = [System.Windows.Forms.Clipboard]::GetImage(); "
            f"if ($img) {{ $img.Save('{str(out).replace(chr(39), chr(39)*2)}', "
            "[System.Drawing.Imaging.ImageFormat]::Png); exit 0 }}; exit 1"
        )
        try:
            proc = subprocess.run([ps, "-NoProfile", "-STA", "-Command", ps_cmd], capture_output=True, timeout=4)
            if proc.returncode == 0 and out.exists():
                return out
        except Exception:
            return None
        return None
    if not shutil.which("xclip"):
        return None
    try:
        targets = subprocess.run(
            ["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if targets.returncode != 0:
            return None
        avail = {ln.strip().lower() for ln in targets.stdout.splitlines() if ln.strip()}
        for mime, ext in (("image/png", "png"), ("image/jpeg", "jpg"), ("image/webp", "webp")):
            if mime in avail:
                img = subprocess.run(
                    ["xclip", "-selection", "clipboard", "-t", mime, "-o"],
                    capture_output=True,
                    timeout=3,
                )
                if img.returncode == 0 and img.stdout:
                    out = get_media_dir(cfg) / f"paste_{int(time.time() * 1000)}.{ext}"
                    out.write_bytes(img.stdout)
                    return out
    except Exception:
        return None
    return None


def paste_clipboard_text() -> str:
    """Read plain text from the system clipboard."""
    if _IS_WIN:
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if not ps:
            return ""
        try:
            proc = subprocess.run(
                [ps, "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            return proc.stdout if proc.returncode == 0 else ""
        except Exception:
            return ""
    if sys.platform == "darwin" and shutil.which("pbpaste"):
        try:
            proc = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=2)
            return proc.stdout if proc.returncode == 0 else ""
        except Exception:
            return ""
    if shutil.which("xclip"):
        try:
            proc = subprocess.run(
                ["xclip", "-selection", "clipboard", "-o"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            return proc.stdout if proc.returncode == 0 else ""
        except Exception:
            return ""
    if shutil.which("wl-paste"):
        try:
            proc = subprocess.run(["wl-paste", "-n"], capture_output=True, text=True, timeout=2)
            return proc.stdout if proc.returncode == 0 else ""
        except Exception:
            return ""
    return ""


async def save_response_images(images: list, cfg: dict | None = None) -> list[Path]:
    """Save any images returned by Gemini Web to media_dir and report paths."""
    if not images:
        return []
    media_dir = get_media_dir(cfg)
    saved: list[Path] = []
    seen_urls: set[str] = set()
    for img in images:
        url = str(getattr(img, "url", "") or "")
        if url and url in seen_urls:
            continue
        if url:
            seen_urls.add(url)
        try:
            out_path = await img.save(path=str(media_dir))
            if out_path:
                p = Path(out_path)
                saved.append(p)
                if _RAW_MODE:
                    print(f"[image] {p}")
                else:
                    print(f"{style('●', tcolor('bullet_ok'))} {style(f'Saved image: {p}', tcolor('accent'))}")
        except Exception as exc:
            print(style(f"● Failed to save image: {exc}", tcolor("bullet_warn")), file=sys.stderr)
    return saved


def resolve_auto_model(prompt: str, cfg: dict, agent: bool = False, has_files: bool = False) -> str:
    """Route a prompt to lite, helium, or neon based on complexity."""
    low = (prompt or "").lower()
    hard_cues = (
        "prove",
        "derive",
        "debug",
        "refactor",
        "architecture",
        "step by step",
        "theorem",
        "analyze",
        "compare",
    )
    if len(prompt) > 600 or any(cue in low for cue in hard_cues):
        return resolve_model_arg("neon", cfg) or "e6fa609c3fa255c0"
    complex_agent_cues = ("edit", "write", "fix", "create", "build", "gui", "app", "script", "test")
    if len(prompt) < 160 and not has_files and "```" not in prompt:
        if not agent or not any(cue in low for cue in complex_agent_cues):
            return resolve_model_arg("lite", cfg) or "8c46e95b1a07cecc"
    return resolve_model_arg("helium", cfg) or "56fdd199312815e2"


async def run_compare(
    client: GeminiClient,
    prompt: str,
    raw_models: list[str],
    pending_files: list[Path],
    cfg: dict,
) -> str:
    """Query multiple models in parallel on the same prompt and display side-by-side results."""
    models: list[tuple[str, str | None]] = []
    for raw in raw_models:
        resolved = resolve_model_arg(raw, cfg)
        if resolved == "auto":
            resolved = resolve_auto_model(prompt, cfg, has_files=bool(pending_files))
        models.append((model_label(resolved, cfg), resolved))

    spinner = Spinner(f"Querying {len(models)} models...")
    spinner.start()

    async def _one(lbl: str, mid: str | None):
        t0 = time.monotonic()
        try:
            resp = await client.generate_content(prompt, files=pending_files or None, model=mid)
            dt = time.monotonic() - t0
            _dbg.debug("run_compare: %s ok in %.2fs (len=%d)", lbl, dt, len(resp.text or ""))
            return lbl, resp.text or "", getattr(resp, "images", None) or [], dt, None
        except Exception as exc:
            dt = time.monotonic() - t0
            _dbg.warning("run_compare: %s failed in %.2fs: %s", lbl, dt, exc)
            return lbl, "", [], dt, exc

    try:
        results = await asyncio.gather(*(_one(lbl, mid) for lbl, mid in models))
    finally:
        await spinner.stop()

    combined: list[str] = []
    for lbl, text, imgs, dt, err in results:
        if err is not None:
            if _RAW_MODE:
                print(f"=== {lbl} ({dt:.1f}s) [ERROR] ===\n{err}\n")
            else:
                print(f"\n{style('●', tcolor('bullet_err'))} {style(f'{lbl} · {dt:.1f}s', '1')} {style(str(err), tcolor('bullet_err'))}")
            continue
        if _RAW_MODE:
            print(f"=== {lbl} ({dt:.1f}s) ===\n{text.strip()}\n")
        else:
            print(f"\n{style('●', tcolor('accent'))} {style(lbl, '1')} {style(f'· {dt:.1f}s', tcolor('muted'))}")
            await render_reply(text, cfg=cfg)
        await save_response_images(imgs, cfg)
        combined.append(f"[{lbl}]\n{text.strip()}")
    pending_files.clear()
    return "\n\n".join(combined)
    print(style(f"Copied {len(text)} chars to clipboard.", "2"))


async def send_repl_turn(
    chat,
    prompt: str,
    pending_files: list[Path],
    label: str,
    stream: bool,
    cfg: dict | None = None,
    silent_if_tool: bool = False,
    skip_extra_rpcs: bool = True,
    buffer_reply: bool = False,
) -> tuple[str, str]:
    """Send one REPL turn; stream non-tool text live and buffer tool tags silently."""
    t0 = time.monotonic()
    spinner = Spinner("Thinking...")
    spinner.start()
    conf = cfg or {}
    thoughts = ""
    thought_start: float | None = None
    out_images: list = []
    req_timeout = float(conf.get("request_timeout", 120))
    reply = ""
    streamed_live = False
    _dbg.debug(
        "send_repl_turn: model=%s stream=%s silent_if_tool=%s prompt_len=%d files=%d",
        label,
        stream,
        silent_if_tool,
        len(prompt),
        len(pending_files),
    )
    gclient = getattr(chat, "geminiclient", None) if skip_extra_rpcs else None
    orig_sync, orig_usage = _patch_skip_extra_rpcs(gclient)
    try:
        async def _run_turn() -> tuple[str, str, list, bool]:
            loc_reply = ""
            loc_thoughts = ""
            loc_images: list = []
            loc_streamed_live = False
            if silent_if_tool:
                if stream:
                    parts: list[str] = []
                    last_text = ""
                    t_parts: list[str] = []
                    last_thoughts = ""
                    can_stream_live = (not _RAW_MODE) and (not buffer_reply) and sys.stdout.isatty()
                    formatted = use_color(sys.stdout) and bool(conf.get("format_markdown", True))
                    delay_ms = float(conf.get("typing_delay_ms", 8))
                    animate = can_stream_live and bool(conf.get("typing_animation", True)) and delay_ms > 0
                    show_thoughts = can_stream_live and bool(conf.get("show_thoughts_preview", True))
                    indent = "  " if formatted else ""
                    writer: MarkdownStreamWriter | None = None
                    is_tool_reply = False
                    pending_text = ""
                    thought_printed = False
                    elicitation_cut = False

                    async def _emit_live(txt: str) -> None:
                        if not txt:
                            return
                        if writer is not None:
                            await writer.feed(txt)
                        else:
                            print(txt, end="", flush=True)

                    async for chunk in chat.send_message_stream(
                        prompt, files=pending_files or None, current_retry=1
                    ):
                        t_delta = getattr(chunk, "thoughts_delta", "") or ""
                        t_full = getattr(chunk, "thoughts", "") or ""
                        if t_delta or t_full:
                            nonlocal thought_start
                            if thought_start is None:
                                thought_start = time.monotonic()
                            if t_delta:
                                t_parts.append(t_delta)
                            if t_full:
                                last_thoughts = t_full
                            if not loc_streamed_live and not is_tool_reply:
                                preview = _thought_spinner_preview(last_thoughts or "".join(t_parts))
                                if preview:
                                    spinner.label = f"Thinking: {preview}"
                        if chunk.text_delta:
                            parts.append(chunk.text_delta)
                            if not is_tool_reply and not elicitation_cut:
                                pending_text += chunk.text_delta
                                m_tool = _TOOL_TAG_PREFIX_RE.search(pending_text)
                                if m_tool:
                                    is_tool_reply = True
                                    if loc_streamed_live and m_tool.start() > 0:
                                        await _emit_live(pending_text[: m_tool.start()])
                                    elif not loc_streamed_live:
                                        spinner.label = "Preparing tool call..."
                                    pending_text = ""
                                elif can_stream_live:
                                    el_idx = pending_text.lower().find("<elicitationsgroup")
                                    if el_idx != -1:
                                        pending_text = pending_text[:el_idx]
                                        elicitation_cut = True
                                    last_lt = pending_text.rfind("<")
                                    last_gt = pending_text.rfind(">")
                                    if last_lt > last_gt:
                                        safe = pending_text[:last_lt]
                                        pending_text = pending_text[last_lt:]
                                    else:
                                        safe = pending_text
                                        pending_text = ""
                                    if not loc_streamed_live:
                                        if safe and (len(safe.lstrip()) >= 8 or "\n" in safe):
                                            await spinner.stop()
                                            if show_thoughts and not thought_printed:
                                                full_t = last_thoughts or "".join(t_parts)
                                                if full_t.strip():
                                                    dt = max(0.1, time.monotonic() - (thought_start or t0))
                                                    print(format_thought_line(full_t, dt))
                                                    thought_printed = True
                                            writer = (
                                                MarkdownStreamWriter(formatted, animate, delay_ms, indent=indent)
                                                if (formatted or animate)
                                                else None
                                            )
                                            loc_streamed_live = True
                                        else:
                                            pending_text = safe + pending_text
                                            safe = ""
                                    if loc_streamed_live and safe:
                                        await _emit_live(safe)
                        if chunk.text:
                            last_text = chunk.text
                        c_imgs = getattr(chunk, "images", None)
                        if c_imgs:
                            loc_images = list(c_imgs)
                    if loc_streamed_live:
                        if pending_text and not is_tool_reply and not _TOOL_TAG_PREFIX_RE.search(pending_text):
                            el_idx = pending_text.lower().find("<elicitationsgroup")
                            if el_idx != -1:
                                pending_text = pending_text[:el_idx]
                            await _emit_live(pending_text)
                        if writer is not None:
                            await writer.finish()
                        else:
                            print()
                    loc_reply = last_text or "".join(parts)
                    loc_thoughts = last_thoughts or "".join(t_parts)
                else:
                    response = await chat.send_message(
                        prompt, files=pending_files or None, current_retry=1
                    )
                    loc_reply = response.text or ""
                    loc_thoughts = getattr(response, "thoughts", "") or ""
                    loc_images = list(getattr(response, "images", None) or [])
                return loc_reply, loc_thoughts, loc_images, loc_streamed_live
            elif stream:
                async def stop_before_stream() -> None:
                    await spinner.stop()

                loc_reply, loc_thoughts = await print_stream(
                    chat.send_message_stream(
                        prompt, files=pending_files or None, current_retry=1
                    ),
                    on_first_chunk=stop_before_stream,
                    cfg=conf,
                    out_images=loc_images,
                    on_thought=lambda p: setattr(spinner, "label", f"Thinking: {p}"),
                )
                return loc_reply, loc_thoughts, loc_images, False
            else:
                response = await chat.send_message(
                    prompt, files=pending_files or None, current_retry=1
                )
                loc_reply = response.text or ""
                loc_thoughts = getattr(response, "thoughts", "") or ""
                loc_images = list(getattr(response, "images", None) or [])
                return loc_reply, loc_thoughts, loc_images, False

        if req_timeout > 0:
            turn_task = asyncio.create_task(_run_turn())
            done, _ = await asyncio.wait({turn_task}, timeout=req_timeout)
            if turn_task not in done:
                turn_task.cancel()
                await asyncio.wait({turn_task}, timeout=2.0)
                gclient = getattr(chat, "geminiclient", None)
                if gclient is not None:
                    try:
                        await asyncio.wait_for(gclient.close(), timeout=1.0)
                    except Exception:
                        pass
                raise asyncio.TimeoutError
            reply, thoughts, out_images, streamed_live = turn_task.result()
        else:
            reply, thoughts, out_images, streamed_live = await _run_turn()

        await spinner.stop()
        pending_files.clear()
        if silent_if_tool:
            if parse_tool_call(reply) is not None:
                _dbg.debug(
                    "send_repl_turn: tool reply in %.2fs (model=%s reply_len=%d thoughts_len=%d)",
                    time.monotonic() - t0,
                    label,
                    len(reply),
                    len(thoughts),
                )
                return reply, thoughts
            if buffer_reply:
                return reply, thoughts
            if streamed_live:
                await save_response_images(out_images, conf)
            else:
                if not _RAW_MODE and sys.stdout.isatty():
                    if thoughts.strip() and conf.get("show_thoughts_preview", True):
                        dt = max(0.1, time.monotonic() - (thought_start or t0))
                        print(format_thought_line(thoughts, dt))
                await render_reply(reply, cfg=conf)
                await save_response_images(out_images, conf)
        elif stream:
            await save_response_images(out_images, conf)
        else:
            if not _RAW_MODE and sys.stdout.isatty():
                if thoughts.strip() and conf.get("show_thoughts_preview", True):
                    print(format_thought_line(thoughts, max(0.1, time.monotonic() - t0)))
            await render_reply(reply, cfg=conf)
            await save_response_images(out_images, conf)
    except asyncio.TimeoutError:
        await spinner.stop()
        pending_files.clear()
        _dbg.error("send_repl_turn: timed out after %.0fs (model=%s)", req_timeout, label)
        print(
            style(
                f"\n● Request timed out after {req_timeout:.0f}s (try /new or /model lite).",
                "33",
                sys.stderr,
            ),
            file=sys.stderr,
        )
        return "", ""
    except Exception:
        _dbg.exception("send_repl_turn: failed (model=%s)", label)
        raise
    finally:
        _restore_extra_rpcs(gclient, orig_sync, orig_usage)
        await spinner.stop()

    elapsed = time.monotonic() - t0
    _dbg.debug(
        "send_repl_turn: done in %.2fs (model=%s reply_len=%d thoughts_len=%d images=%d)",
        elapsed,
        label,
        len(reply),
        len(thoughts),
        len(out_images),
    )
    if not _RAW_MODE and sys.stdout.isatty():
        print(style(f"─ {label} · {elapsed:.1f}s", "2"))
    return reply, thoughts


@dataclass
class ToolCall:
    """Parsed local tool invocation from an agent reply."""

    tool: str
    arg: str
    content: str = ""
    extra: str = ""


@dataclass
class WatchConfig:
    interval_sec: float
    prompt: str
    repeat: bool = True
    fired_count: int = 0


def parse_watch_interval(spec: str) -> float | None:
    """Parse duration like '30s', '10m', '1h', or plain seconds into positive float seconds."""
    s = (spec or "").strip().lower()
    if not s:
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours)?", s)
    if not m:
        return None
    val = float(m.group(1))
    if val <= 0:
        return None
    unit = m.group(2) or "s"
    mult = 60.0 if unit.startswith("m") else (3600.0 if unit.startswith("h") else 1.0)
    sec = val * mult
    return sec if sec >= 0.2 else 0.2


def format_watch_interval(sec: float) -> str:
    if sec >= 3600 and sec % 3600 == 0:
        return f"{int(sec // 3600)}h"
    if sec >= 60 and sec % 60 == 0:
        return f"{int(sec // 60)}m"
    if float(sec).is_integer():
        return f"{int(sec)}s"
    return f"{sec:.1f}s"


_ACTIVE_WATCH: WatchConfig | None = None
_WATCH_WAKE_QUEUE: asyncio.Queue[str] | None = None
_TURN_BUSY = False


def set_watch_state(
    interval_sec: float | None,
    prompt: str = "",
    repeat: bool = True,
    off: bool = False,
) -> str:
    """Arm, update, or clear the active same-session background watcher."""
    global _ACTIVE_WATCH
    if off or interval_sec is None:
        _ACTIVE_WATCH = None
        return "Watch disabled."
    clean_prompt = (prompt or "").strip() or "Check for updates and report if anything new needs attention."
    _ACTIVE_WATCH = WatchConfig(
        interval_sec=float(interval_sec),
        prompt=clean_prompt,
        repeat=bool(repeat),
        fired_count=0,
    )
    mode_lbl = "repeating" if _ACTIVE_WATCH.repeat else "one-shot"
    return (
        f"Watch armed ({mode_lbl} every {format_watch_interval(_ACTIVE_WATCH.interval_sec)}): "
        f"{_ACTIVE_WATCH.prompt}"
    )


def get_watch_status() -> str:
    if _ACTIVE_WATCH is None:
        return "Watch is off."
    mode_lbl = "repeating" if _ACTIVE_WATCH.repeat else "one-shot"
    return (
        f"Watch active ({mode_lbl} every {format_watch_interval(_ACTIVE_WATCH.interval_sec)}, "
        f"fired={_ACTIVE_WATCH.fired_count}): {_ACTIVE_WATCH.prompt}"
    )


def parse_watch_args(arg_text: str) -> tuple[bool, float | None, str, bool]:
    """Parse '/watch [off|status|<interval> [repeat|once] <prompt>]'."""
    raw = (arg_text or "").strip()
    if not raw or raw.lower() in ("status", "info"):
        return False, None, "", True
    if raw.lower() in ("off", "stop", "cancel", "clear", "none"):
        return True, None, "", True
    parts = raw.split(maxsplit=1)
    sec = parse_watch_interval(parts[0])
    if sec is None:
        raise ValueError(f"Invalid watch interval '{parts[0]}'. Use e.g. 30s, 10m, 1h, or 'off'.")
    rest = parts[1].strip() if len(parts) > 1 else ""
    repeat = True
    if rest.lower().startswith("once "):
        repeat = False
        rest = rest[5:].strip()
    elif rest.lower() == "once":
        repeat = False
        rest = ""
    elif rest.lower().startswith("repeat "):
        repeat = True
        rest = rest[7:].strip()
    return False, sec, rest, repeat


WATCH_TAG_RE = re.compile(
    r"(?<!`)<watch\b([^>]*)>(.*?)</watch>|<watch\b([^>]*?)/>",
    re.DOTALL | re.IGNORECASE,
)


def _apply_watch_tags(text: str) -> str:
    """Extract and apply <watch ...>...</watch> or <watch off/> tags outside fenced blocks."""
    if "<watch" not in text.lower():
        return text
    parts = text.split("```")
    for idx in range(0, len(parts), 2):
        def _repl(m: re.Match) -> str:
            attrs = (m.group(1) if m.group(1) is not None else m.group(3)) or ""
            body = (m.group(2) if m.group(1) is not None else "") or ""
            off_m = re.search(r"\boff\s*=\s*[\"\']?(true|1|yes)[\"\']?", attrs, re.I) or re.search(r"^\s*off\b", attrs.strip(), re.I)
            if off_m:
                set_watch_state(None, off=True)
                return ""
            iv_m = re.search(r"\binterval\s*=\s*[\"\']([^\"\']+)[\"\']", attrs, re.I)
            rep_m = re.search(r"\brepeat\s*=\s*[\"\']?(true|false|1|0|yes|no)[\"\']?", attrs, re.I)
            repeat = True
            if rep_m:
                repeat = rep_m.group(1).lower() in ("true", "1", "yes")
            sec = parse_watch_interval(iv_m.group(1)) if iv_m else 300.0
            if sec is None:
                sec = 300.0
            set_watch_state(sec, prompt=body.strip(), repeat=repeat, off=False)
            return ""
        parts[idx] = WATCH_TAG_RE.sub(_repl, parts[idx])
    return "```".join(parts)


TOOL_SCAN_RE = re.compile(
    r"```.*?```"
    r"|`[^`\n]+`"
    r"|<run>((?:(?!</?run>).)*?)</run>"
    r"|<read>((?:(?!</?read>).)*?)</read>"
    r"""|<write\s+path=["']([^"']+)["']\s*>(.*?)</write>"""
    r"""|<edit\s+path=["']([^"']+)["']\s*>\s*<old>(.*?)</old>\s*<new>(.*?)</new>\s*</edit>"""
    r"|<view>((?:(?!</?view>).)*?)</view>",
    re.DOTALL,
)


def parse_tool_calls(text: str) -> list[ToolCall]:
    """Return all real ToolCall XML tags outside code spans, in order."""
    calls: list[ToolCall] = []
    for match in TOOL_SCAN_RE.finditer(text):
        if match.group(1) is not None:
            calls.append(ToolCall("run", match.group(1)))
        elif match.group(2) is not None:
            calls.append(ToolCall("read", match.group(2)))
        elif match.group(3) is not None:
            calls.append(ToolCall("write", match.group(3), match.group(4)))
        elif match.group(5) is not None:
            calls.append(ToolCall("edit", match.group(5), match.group(6), match.group(7)))
        elif match.group(8) is not None:
            calls.append(ToolCall("view", match.group(8)))
    return calls


def parse_tool_call(text: str) -> ToolCall | None:
    """Return the first real ToolCall XML tag outside code spans, or None."""
    calls = parse_tool_calls(text)
    return calls[0] if calls else None


_CONFIRM_ACTIVE = False


def confirm_action(prompt_text: str, auto_approve: bool) -> bool:
    """Ask single-line [y/N] confirmation and clear the prompt line afterwards."""
    global _CONFIRM_ACTIVE
    if auto_approve:
        return True
    if not sys.stdin.isatty():
        return False
    fd = sys.stdin.fileno()
    saved_tty = None
    if not _IS_WIN:
        saved_tty = termios.tcgetattr(fd)
        cooked_tty = termios.tcgetattr(fd)
        cooked_tty[3] |= termios.ICANON | termios.ECHO
    _CONFIRM_ACTIVE = True
    rec = sys.stdout if isinstance(sys.stdout, _ReplScreenLog) else None
    rec_was_paused = rec.paused if rec is not None else False
    if rec is not None:
        rec.paused = True
    try:
        if not _IS_WIN:
            termios.tcsetattr(fd, termios.TCSADRAIN, cooked_tty)
        answer = input(prompt_text).strip().lower()
    except (EOFError, KeyboardInterrupt):
        if use_color(sys.stdout):
            sys.stdout.write("\r\033[2K")
            sys.stdout.flush()
        else:
            print()
        return False
    finally:
        _CONFIRM_ACTIVE = False
        if not _IS_WIN and saved_tty is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved_tty)
        if rec is not None:
            rec.paused = rec_was_paused
    if use_color(sys.stdout):
        if rec is not None:
            rec.paused = True
        sys.stdout.write("\033[1A\r\033[2K")
        sys.stdout.flush()
        if rec is not None:
            rec.paused = rec_was_paused
    return answer in ("y", "yes")


def truncate_output(text: str, limit: int) -> str:
    """Truncate tool output to configured character budget."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[truncated {len(text) - limit} chars]"


def _record_tool(
    tool_log: list[dict] | None, tool: str, label: str, detail: str
) -> None:
    """Append last tool output/diff to history if tracking is enabled."""
    if tool_log is not None:
        tool_log.append({"tool": tool, "label": label, "detail": detail})


_GUI_LAUNCH_BINS = {
    "wine",
    "wine64",
    "proton",
    "xdg-open",
    "brave",
    "brave-browser",
    "brave-browser-stable",
    "firefox",
    "chromium",
    "google-chrome",
    "obsidian",
    "spotify",
    "discord",
    "mpv",
    "vlc",
    "code",
    "steam",
}
_GUI_LAUNCH_WRAPPERS = {
    "nohup",
    "setsid",
    "env",
    "gamemoderun",
    "mangohud",
    "nice",
    "ionice",
    "taskset",
    "pkexec",
}
_GUI_QUERY_FLAGS = {"--version", "-v", "-V", "--help", "-h", "help"}


def _is_gui_launch_cmd(cmd: str) -> bool:
    """Return True when the final command segment launches a GUI/media app."""
    raw = (cmd or "").strip()
    if not raw or raw.endswith("&"):
        return False
    seg = re.split(r"(?:&&|;)", raw)[-1].strip()
    if not seg or "|" in seg:
        return False
    try:
        tokens = shlex.split(seg)
    except ValueError:
        tokens = seg.split()
    if not tokens:
        return False
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if "=" in tok and not tok.startswith("-") and tok.split("=", 1)[0].replace("_", "").isalnum():
            idx += 1
            continue
        base = os.path.basename(tok).lower()
        if base in _GUI_LAUNCH_WRAPPERS:
            idx += 1
            continue
        if base not in _GUI_LAUNCH_BINS:
            return False
        rest = {t.lower() for t in tokens[idx + 1 :]}
        return not bool(rest & _GUI_QUERY_FLAGS)
    return False


def _run_shell_command_win(
    cmd: str,
    timeout: float,
    gui_detach_sec: float = 2.5,
    _force_detach_sec: float | None = None,
) -> tuple[int | None, str, str, bool, bool]:
    """Run PowerShell/cmd command on Windows without hanging on detached GUI apps."""
    max_buf = 256 * 1024
    ps = shutil.which("powershell") or shutil.which("pwsh")
    argv = [ps, "-NoProfile", "-Command", cmd] if ps else ["cmd.exe", "/c", cmd]
    proc = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    out_buf = bytearray()
    err_buf = bytearray()

    def _reader(stream, buf: bytearray) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                if len(buf) < max_buf:
                    buf.extend(chunk[: max_buf - len(buf)])
        except Exception:
            pass

    t_out = threading.Thread(target=_reader, args=(proc.stdout, out_buf), daemon=True)
    t_err = threading.Thread(target=_reader, args=(proc.stderr, err_buf), daemon=True)
    t_out.start()
    t_err.start()

    detach_sec = (
        _force_detach_sec
        if _force_detach_sec is not None
        else (gui_detach_sec if (gui_detach_sec > 0 and _is_gui_launch_cmd(cmd)) else None)
    )
    start = time.monotonic()
    rc: int | None = None
    timed_out = False
    detached = False
    while True:
        rc = proc.poll()
        if rc is not None:
            break
        elapsed = time.monotonic() - start
        if detach_sec is not None and elapsed >= detach_sec:
            rc = 0
            detached = True
            break
        if elapsed >= timeout:
            timed_out = True
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=3,
                )
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            break
        time.sleep(0.05)

    if not detached:
        t_out.join(timeout=0.5)
        t_err.join(timeout=0.5)
    return (
        rc,
        out_buf.decode("utf-8", errors="replace"),
        err_buf.decode("utf-8", errors="replace"),
        timed_out,
        detached,
    )


def _run_shell_command(
    cmd: str,
    timeout: float,
    gui_detach_sec: float = 2.5,
    _force_detach_sec: float | None = None,
) -> tuple[int | None, str, str, bool, bool]:
    """Run shell command without hanging on backgrounded FDs or detached GUI apps.

    Returns (returncode, stdout_str, stderr_str, timed_out, detached).
    """
    if _IS_WIN:
        return _run_shell_command_win(
            cmd, timeout, gui_detach_sec=gui_detach_sec, _force_detach_sec=_force_detach_sec
        )
    max_buf = 256 * 1024
    proc = subprocess.Popen(
        ["bash", "-lc", cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    sel = selectors.DefaultSelector()
    out_buf = bytearray()
    err_buf = bytearray()
    fd_map: dict[int, tuple[object, bytearray]] = {}
    for stream, buf in ((proc.stdout, out_buf), (proc.stderr, err_buf)):
        if stream is not None:
            fd = stream.fileno()
            os.set_blocking(fd, False)
            sel.register(fd, selectors.EVENT_READ, data=buf)
            fd_map[fd] = (stream, buf)

    start = time.monotonic()
    detach_sec = (
        _force_detach_sec
        if _force_detach_sec is not None
        else (gui_detach_sec if (gui_detach_sec > 0 and _is_gui_launch_cmd(cmd)) else None)
    )
    exited_at: float | None = None
    rc: int | None = None
    timed_out = False
    detached = False

    def _drain_ready(events: list[tuple[selectors.SelectorKey, int]]) -> None:
        for key, _ in events:
            fd = key.fd
            buf = key.data
            try:
                chunk = os.read(fd, 8192)
            except BlockingIOError:
                continue
            except OSError:
                chunk = b""
            if not chunk:
                try:
                    sel.unregister(fd)
                except Exception:
                    pass
                stream_obj = fd_map.pop(fd, (None, None))[0]
                if stream_obj is not None:
                    try:
                        stream_obj.close()
                    except Exception:
                        pass
            elif len(buf) < max_buf:
                buf.extend(chunk[: max_buf - len(buf)])

    try:
        while fd_map or proc.poll() is None:
            now = time.monotonic()
            elapsed = now - start
            rc = proc.poll()

            if rc is not None:
                if exited_at is None:
                    exited_at = now
                if not fd_map:
                    break
                rem_grace = 0.2 - (now - exited_at)
                if rem_grace <= 0:
                    detached = True
                    break
                wait_slice = min(0.1, rem_grace)
            else:
                if detach_sec is not None and elapsed >= detach_sec:
                    rc = 0
                    detached = True
                    break
                if elapsed >= timeout:
                    timed_out = True
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=0.2)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except OSError:
                            pass
                        try:
                            proc.wait(timeout=0.2)
                        except Exception:
                            pass
                    break
                deadlines = [timeout - elapsed]
                if detach_sec is not None:
                    deadlines.append(detach_sec - elapsed)
                wait_slice = max(0.01, min(0.1, min(deadlines)))

            events = sel.select(timeout=wait_slice)
            if events:
                _drain_ready(events)
    finally:
        for fd in list(fd_map):
            try:
                sel.unregister(fd)
            except Exception:
                pass
            stream_obj = fd_map.pop(fd, (None, None))[0]
            if stream_obj is not None:
                try:
                    stream_obj.close()
                except Exception:
                    pass
        try:
            sel.close()
        except Exception:
            pass

    if not timed_out and not detached and rc is None:
        rc = proc.poll()

    return (
        rc,
        out_buf.decode("utf-8", errors="replace"),
        err_buf.decode("utf-8", errors="replace"),
        timed_out,
        detached,
    )


def execute_tool(
    call: ToolCall,
    cfg: dict,
    perm_mode: str = "ask",
    plan_mode: bool = False,
    tool_log: list[dict] | None = None,
    attach_files: list[Path] | None = None,
) -> str:
    """Execute one local agent tool with permission/plan checks and return XML tool_result."""
    limit = int(cfg.get("agent_output_chars", 8000))
    cmd_timeout = float(cfg.get("agent_cmd_timeout", 30))

    if plan_mode and call.tool not in ("read", "view"):
        print(
            f"{style('●', '33')} {style(f'Blocked {call.tool} (plan mode — use /plan to exit)', '2')}"
        )
        return (
            f'<tool_result tool="{call.tool}" status="blocked">'
            "Blocked in plan mode (read-only).</tool_result>"
        )

    if call.tool == "read":
        raw_path = call.arg.strip()
        path = Path(raw_path).expanduser()
        try:
            text = truncate_output(path.read_text(encoding="utf-8", errors="replace"), limit)
            _record_tool(tool_log, "read", raw_path, text)
            name = Path(raw_path).name or raw_path
            if not _RAW_MODE:
                print(
                    f"{style('●', tcolor('bullet_ok'))} "
                    f"{style('Explored', '1')} {style(f'1 file ({name})', tcolor('muted'))}"
                )
            return f'<tool_result tool="read" path="{raw_path}">\n{text}\n</tool_result>'
        except OSError as exc:
            print(f"{style('●', '31')} Read {raw_path} failed: {exc}", file=sys.stderr)
            return f'<tool_result tool="read" path="{raw_path}" status="error">{exc}</tool_result>'

    if call.tool == "view":
        raw_path = call.arg.strip()
        path = Path(raw_path).expanduser()
        if not path.is_file():
            print(f"{style('●', '31')} View {raw_path}: file not found", file=sys.stderr)
            return f'<tool_result tool="view" path="{raw_path}" status="error">File not found.</tool_result>'
        try:
            size = path.stat().st_size
            if size > 20 * 1024 * 1024:
                print(f"{style('●', '31')} View {raw_path}: file too large (>20 MB)", file=sys.stderr)
                return f'<tool_result tool="view" path="{raw_path}" status="error">File too large (>20 MB).</tool_result>'
            if attach_files is not None:
                resolved = path.resolve()
                if resolved not in {p.resolve() for p in attach_files}:
                    attach_files.append(path)
            _record_tool(tool_log, "view", raw_path, f"Attached {path.name} ({size} bytes)")
            name = path.name or raw_path
            if not _RAW_MODE:
                print(
                    f"{style('●', tcolor('bullet_ok'))} "
                    f"{style('Viewed', '1')} {style(f'1 file ({name})', tcolor('muted'))}"
                )
            return (
                f'<tool_result tool="view" path="{raw_path}" status="ok">'
                f"Attached {name} ({size} bytes) for visual inspection in this turn."
                "</tool_result>"
            )
        except OSError as exc:
            print(f"{style('●', '31')} View {raw_path} failed: {exc}", file=sys.stderr)
            return f'<tool_result tool="view" path="{raw_path}" status="error">{exc}</tool_result>'

    if call.tool == "edit":
        raw_path = call.arg.strip()
        old_text, new_text = call.content, call.extra
        path = Path(raw_path).expanduser()
        if not path.is_file():
            print(f"{style('●', '31')} Edit {raw_path}: file not found", file=sys.stderr)
            return f'<tool_result tool="edit" path="{raw_path}" status="error">File not found.</tool_result>'
        try:
            existing = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"{style('●', '31')} Edit {raw_path} failed: {exc}", file=sys.stderr)
            return f'<tool_result tool="edit" path="{raw_path}" status="error">{exc}</tool_result>'

        matches = existing.count(old_text)
        if matches == 0:
            print(f"{style('●', '31')} Edit {raw_path}: target text not found", file=sys.stderr)
            return f'<tool_result tool="edit" path="{raw_path}" status="error">Target text not found.</tool_result>'
        if matches > 1:
            print(
                f"{style('●', '31')} Edit {raw_path}: matched {matches} times",
                file=sys.stderr,
            )
            return (
                f'<tool_result tool="edit" path="{raw_path}" status="error">'
                f"Matched {matches} times; add surrounding context.</tool_result>"
            )

        auto_edit = perm_mode in ("accept-edits", "yolo")
        if not confirm_action(f"{style('?', '33')} Edit {raw_path}? [y/N]: ", auto_edit):
            print(f"{style('●', tcolor('bullet_warn'))} {style(f'Declined edit {raw_path}', tcolor('muted'))}")
            return '<tool_result tool="edit" status="denied">User declined this action.</tool_result>'

        try:
            updated = existing.replace(old_text, new_text, 1)
            path.write_text(updated, encoding="utf-8")
            diff = "".join(
                difflib.unified_diff(
                    existing.splitlines(keepends=True),
                    updated.splitlines(keepends=True),
                    fromfile=raw_path,
                    tofile=raw_path,
                )
            )
            _record_tool(tool_log, "edit", raw_path, diff or "(no diff)")
            old_n = max(1, len(old_text.splitlines()))
            new_n = max(1, len(new_text.splitlines()))
            name = Path(raw_path).name or raw_path
            if not _RAW_MODE:
                print(
                    f"{style('●', tcolor('bullet_ok'))} "
                    f"{style('Edited', '1')} {style(f'1 file ({name})', tcolor('muted'))}  "
                    f"{style('(ctrl+o to expand)', tcolor('muted'))}"
                )
            return f'<tool_result tool="edit" path="{raw_path}" status="ok">Edited {raw_path} (-{old_n}/+{new_n} lines).</tool_result>'
        except OSError as exc:
            print(f"{style('●', tcolor('bullet_err'))} Edit {raw_path} failed: {exc}", file=sys.stderr)
            return f'<tool_result tool="edit" path="{raw_path}" status="error">{exc}</tool_result>'

    if call.tool == "run":
        cmd = call.arg.strip()
        short_cmd = cmd if len(cmd) <= 48 else cmd[:45] + "..."
        auto_run = perm_mode == "yolo"
        if not confirm_action(f"{style('?', tcolor('bullet_warn'))} Run `{short_cmd}`? [y/N]: ", auto_run):
            print(f"{style('●', tcolor('bullet_warn'))} {style(f'Declined `{short_cmd}`', tcolor('muted'))}")
            return '<tool_result tool="run" status="denied">User declined this action.</tool_result>'
        try:
            gui_detach = float(cfg.get("agent_gui_detach_sec", 2.5))
            rc, out_s, err_s, timed_out, detached = _run_shell_command(
                cmd,
                timeout=cmd_timeout,
                gui_detach_sec=gui_detach,
            )
            combined = out_s + (("\n[stderr]\n" + err_s) if err_s else "")
            combined = truncate_output(combined.strip(), limit)
            _record_tool(tool_log, "run", cmd, combined)
            if timed_out:
                print(f"{style('●', tcolor('bullet_err'))} Timed out after {cmd_timeout:g}s", file=sys.stderr)
                body = f"Timed out after {cmd_timeout:g}s."
                if combined:
                    body += f"\n{combined}"
                return f'<tool_result tool="run" status="timeout">{body}</tool_result>'
            if detached:
                if not _RAW_MODE:
                    hint = style(" (ctrl+o to expand)", tcolor("muted"))
                    print(
                        f"{style('●', tcolor('bullet_ok'))} {style('Launched', '1')} "
                        f"{style(f'({short_cmd})', tcolor('muted'))} {style('(background)', tcolor('muted'))}{hint}"
                    )
                body = "Launched in background."
                if combined:
                    body += f"\n{combined}"
                return f'<tool_result tool="run" exit="0" status="detached">{body}</tool_result>'
            if not _RAW_MODE:
                mark = style("●", tcolor("bullet_ok")) if rc == 0 else style("●", tcolor("bullet_err"))
                status_s = "" if rc == 0 else style(f" failed (exit={rc})", tcolor("bullet_err"))
                hint = style(" (ctrl+o to expand)", tcolor("muted"))
                print(f"{mark} {style('Ran', '1')} {style(f'({short_cmd})', tcolor('muted'))}{status_s}{hint}")
            return f'<tool_result tool="run" exit="{rc}">\n{combined}\n</tool_result>'
        except Exception as exc:
            print(f"{style('●', tcolor('bullet_err'))} Error: {exc}", file=sys.stderr)
            return f'<tool_result tool="run" status="error">{exc}</tool_result>'

    if call.tool == "write":
        raw_path = call.arg.strip()
        size = len(call.content.encode("utf-8"))
        auto_write = perm_mode in ("accept-edits", "yolo")
        if not confirm_action(f"{style('?', tcolor('bullet_warn'))} Write {raw_path} ({size} bytes)? [y/N]: ", auto_write):
            print(f"{style('●', tcolor('bullet_warn'))} {style(f'Declined write {raw_path}', tcolor('muted'))}")
            return '<tool_result tool="write" status="denied">User declined this action.</tool_result>'
        try:
            path = Path(raw_path).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(call.content, encoding="utf-8")
            _record_tool(tool_log, "write", raw_path, call.content)
            name = Path(raw_path).name or raw_path
            if not _RAW_MODE:
                print(
                    f"{style('●', tcolor('bullet_ok'))} "
                    f"{style('Wrote', '1')} {style(f'1 file ({name})', tcolor('muted'))}  "
                    f"{style('(ctrl+o to expand)', tcolor('muted'))}"
                )
            return f'<tool_result tool="write" path="{raw_path}" status="ok">Wrote {size} bytes.</tool_result>'
        except OSError as exc:
            print(f"{style('●', '31')} Write {raw_path} failed: {exc}", file=sys.stderr)
            return f'<tool_result tool="write" path="{raw_path}" status="error">{exc}</tool_result>'

    return f'<tool_result tool="{call.tool}" status="error">Unknown tool.</tool_result>'


def attach_at_files(prompt_text: str, pending_files: list[Path], announce: bool = True) -> None:
    """Extract existing @path mentions in prompt_text and append unique files."""
    existing = {p.resolve() for p in pending_files}
    for path in extract_at_files(prompt_text, os.getcwd()):
        if path not in existing:
            pending_files.append(path)
            existing.add(path)
            if announce and sys.stdout.isatty():
                print(f"{style('●', '36')} {style(f'Attached {path.name}', '2')}")


async def run_agent_turn(
    chat,
    prompt: str,
    pending_files: list[Path],
    label: str,
    stream: bool,
    cfg: dict,
    primed: bool,
    perm_mode: str = "ask",
    plan_mode: bool = False,
    tool_log: list[dict] | None = None,
    client=None,
    model: str | None = None,
    turn_history: list[dict] | None = None,
) -> tuple[str, str, bool, object]:
    """Run an agent tool loop for one prompt and return (last_reply, last_thoughts, primed, chat)."""
    max_steps = int(cfg.get("agent_max_steps", 0))
    check_interval = int(cfg.get("agent_check_interval", 80))
    auto_cont_cap = int(cfg.get("agent_auto_continue", 0))
    rollover_chars = int(cfg.get("agent_rollover_chars", 45000))
    max_rollovers = int(cfg.get("agent_max_rollovers", 4))
    rollover_count = 0
    seen_calls: dict[tuple[str, str], int] = {}
    repeat_rounds = 0
    chat_chars = 0

    def _recent_conv_block() -> str:
        if not turn_history:
            return ""
        lines = []
        for entry in turn_history[-4:]:
            text = str(entry.get("text", "") or "").strip()
            if not text:
                continue
            if len(text) > 300:
                text = text[:300] + "..."
            role = entry.get("role", "user")
            lines.append(f"- {role}: {text}")
        return ("Recent conversation:\n" + "\n".join(lines) + "\n\n") if lines else ""
    next_prompt = prompt
    rules = load_context_rules(cfg, os.getcwd())
    rules_block = f"\n[PROJECT RULES]\n{rules}\n" if rules else ""
    skills_txt = load_skills_index(cfg, os.getcwd())
    skills_block = f"\n{skills_txt}" if skills_txt else ""
    if not primed:
        next_prompt = (
            AGENT_SYSTEM_PROMPT.format(
                cwd=os.getcwd(), rules_block=rules_block, skills_block=skills_block
            )
            + prompt
        )
        primed = True
    else:
        next_prompt = (
            f"[CLI TOOL BRIDGE] Active in {os.getcwd()}. "
            "Emit <run>/<read>/<write>/<edit>/<view> XML tags (batch multiple independent tags in one reply when helpful). "
            "Fix and verify directly with tools (test every feature/edge case changed, not just syntax); do not stop to explain bugs, dump unrequested code blocks, or ask to apply fixes.\n\n"
            + prompt
        )

    reply = ""
    thoughts = ""
    turn_counts = {"read": 0, "edit": 0, "write": 0, "run": 0, "view": 0}
    steps = 0
    auto_cont = 0
    empty_retries = 0
    require_verify = bool(cfg.get("agent_require_verify", True))
    max_verify_nudges = max(0, int(cfg.get("agent_verify_max_nudges", 1)))
    skip_exts = {
        str(e).lower()
        for e in (cfg.get("agent_verify_skip_exts") or [".md", ".txt", ".rst", ".log"])
    }
    dirty_files: list[str] = []
    last_run_failed = False
    verify_nudges = 0
    followup_spec = str(cfg.get("agent_tool_followup_model", "lite") or "").strip()
    followup_model = resolve_model_arg(followup_spec, cfg) if followup_spec else None
    switched_to_followup = False
    step_label = label

    def _restore_chat_model(cur_chat):
        if switched_to_followup and client is not None:
            return client.start_chat(metadata=getattr(cur_chat, "metadata", None), model=model)
        return cur_chat

    while max_steps <= 0 or steps < max_steps:
        sent_len = len(next_prompt)
        needs_verify = (
            require_verify
            and (not plan_mode)
            and (
                bool(dirty_files)
                or (last_run_failed and (turn_counts["write"] + turn_counts["edit"]) > 0)
            )
            and (verify_nudges < max_verify_nudges)
        )
        reply, turn_thoughts = await send_repl_turn(
            chat,
            next_prompt,
            pending_files,
            step_label,
            stream,
            cfg=cfg,
            silent_if_tool=True,
            skip_extra_rpcs=True,
            buffer_reply=needs_verify,
        )
        chat_chars += sent_len + len(reply or "")
        if turn_thoughts:
            thoughts = turn_thoughts
        if not (reply or "").strip():
            if empty_retries < 1:
                empty_retries += 1
                _dbg.warning("run_agent_turn: empty reply at step=%d, retrying once", steps)
                continue
            _dbg.error("run_agent_turn: empty reply after retry at step=%d, stopping", steps)
            return reply, thoughts, primed, _restore_chat_model(chat)
        empty_retries = 0
        reply = _apply_watch_tags(reply)
        calls = parse_tool_calls(reply)
        _dbg.debug(
            "run_agent_turn: step=%d parsed=%d calls=%s",
            steps,
            len(calls),
            [(c.tool, c.arg[:60]) for c in calls],
        )
        if not calls:
            low = (reply or "").lower()
            is_short_plain = len((reply or "").strip()) < 450 and "```" not in (reply or "")
            hard_cap_markers = (
                "maximum number of tool",
                "0 remaining",
                "0 tool calls remaining",
                "tool limit",
                "tool and search calls",
                "did not include the [cli tool bridge]",
                "cannot intercept xml tags",
                "i encountered an error doing what you asked",
            )
            soft_cont_markers = (
                'reply "continue"',
                'reply **"continue"**',
                "say continue",
            )
            hit_cap = (is_short_plain and any(m in low for m in hard_cap_markers)) or (
                steps > 0 and any(m in low for m in soft_cont_markers)
            )
            if hit_cap and (auto_cont_cap <= 0 or auto_cont < auto_cont_cap):
                auto_cont += 1
                _dbg.warning("run_agent_turn: hit backend cap, auto_cont=%d", auto_cont)
                if client is not None:
                    chat = client.start_chat(model=model)
                    chat_chars = 0
                    switched_to_followup = False
                    step_label = label
                    rules = load_context_rules(cfg, os.getcwd())
                    rules_block = f"\n[PROJECT RULES]\n{rules}\n" if rules else ""
                    skills_txt = load_skills_index(cfg, os.getcwd())
                    skills_block = f"\n{skills_txt}" if skills_txt else ""
                    sys_head = AGENT_SYSTEM_PROMPT.format(
                        cwd=os.getcwd(), rules_block=rules_block, skills_block=skills_block
                    )
                    recent_lines = []
                    for item in (tool_log or [])[-6:]:
                        t_name = item.get("tool", "tool")
                        t_lbl = item.get("label", "")
                        t_det = str(item.get("detail", "")).strip()
                        if len(t_det) > 300:
                            t_det = t_det[:300] + "..."
                        recent_lines.append(f"- [{t_name}] {t_lbl}\n  {t_det}")
                    recent_ctx = "\n".join(recent_lines) or "(none)"
                    next_prompt = (
                        f"{sys_head}"
                        f"[AUTO-CONTINUE CARRY-OVER #{auto_cont}]\n"
                        f"{_recent_conv_block()}"
                        f"Original task:\n{prompt[:1500]}\n\n"
                        f"Recent completed tool actions:\n{recent_ctx}\n\n"
                        f"Previous reply before backend limit:\n{reply[-800:]}\n\n"
                        "Do NOT repeat tool calls already listed above. If you already have enough information, answer the user directly with NO tool tags; otherwise run only the remaining needed steps."
                    )
                    if not _RAW_MODE:
                        print(style(f"↻ Auto-continuing in fresh chat ({auto_cont})...", tcolor("muted")))
                else:
                    if not _RAW_MODE:
                        print(style(f"↻ Auto-continuing ({auto_cont})...", tcolor("muted")))
                    next_prompt = "Continue executing the remaining steps with tool calls."
                continue
            if needs_verify:
                verify_nudges += 1
                _dbg.info(
                    "run_agent_turn: verification nudge #%d (dirty=%s, last_run_failed=%s)",
                    verify_nudges,
                    dirty_files[:6],
                    last_run_failed,
                )
                if not _RAW_MODE:
                    print(style(f"↻ Verifying changes ({verify_nudges})...", tcolor("muted")))
                if switched_to_followup and client is not None:
                    chat = _restore_chat_model(chat)
                    switched_to_followup = False
                    step_label = label
                if last_run_failed:
                    next_prompt = (
                        "[VERIFICATION REQUIRED] Your last command failed after modifying files. "
                        "Fix the failure and run a test via <run> to confirm exit=0 before replying."
                    )
                else:
                    next_prompt = (
                        f"[VERIFICATION REQUIRED] You modified {', '.join(dirty_files[:6])} without testing them. "
                        "Run a real test via <run> (and <view> for visual/GUI output) to verify your changes work before sending your final reply."
                    )
                continue
            total = sum(turn_counts.values())
            if total >= 3 and not _RAW_MODE:
                parts = []
                if turn_counts["read"]:
                    parts.append(f"{turn_counts['read']} reads")
                if turn_counts["edit"] or turn_counts["write"]:
                    parts.append(f"{turn_counts['edit'] + turn_counts['write']} edits")
                if turn_counts["run"]:
                    parts.append(f"{turn_counts['run']} commands")
                if turn_counts["view"]:
                    parts.append(f"{turn_counts['view']} views")
                print(style(f"… {total} actions ({', '.join(parts)}) · ctrl+o to expand", tcolor("muted")))
            return reply, thoughts, primed, _restore_chat_model(chat)
        prev_steps = steps
        batch = calls[: max_steps - steps] if max_steps > 0 else calls
        for call in batch:
            steps += 1
            if call.tool in turn_counts:
                turn_counts[call.tool] += 1
        can_parallel = len(batch) > 1 and (
            all(c.tool == "read" for c in batch)
            or (perm_mode == "yolo" and all(c.tool in ("read", "run") for c in batch))
        )
        if can_parallel:
            results = list(
                await asyncio.gather(
                    *(
                        asyncio.to_thread(
                            execute_tool,
                            call,
                            cfg,
                            perm_mode=perm_mode,
                            plan_mode=plan_mode,
                            tool_log=tool_log,
                            attach_files=pending_files,
                        )
                        for call in batch
                    )
                )
            )
        else:
            results = [
                execute_tool(
                    call,
                    cfg,
                    perm_mode=perm_mode,
                    plan_mode=plan_mode,
                    tool_log=tool_log,
                    attach_files=pending_files,
                )
                for call in batch
            ]
        for call, res in zip(batch, results):
            if call.tool in ("write", "edit") and 'status="ok"' in res:
                p_str = call.arg.strip()
                if Path(p_str).suffix.lower() not in skip_exts:
                    if p_str not in dirty_files:
                        dirty_files.append(p_str)
                    last_run_failed = False
            elif call.tool == "run":
                if (
                    'exit="0"' in res
                    and 'status="timeout"' not in res
                    and 'status="error"' not in res
                    and 'status="denied"' not in res
                ):
                    dirty_files.clear()
                    last_run_failed = False
                elif 'status="denied"' not in res:
                    last_run_failed = True
            elif call.tool == "view" and 'status="ok"' in res and not last_run_failed:
                dirty_files.clear()
        ro_tools = ("read", "run", "view")
        for call in batch:
            if call.tool in ro_tools:
                key = (call.tool, call.arg.strip())
                seen_calls[key] = seen_calls.get(key, 0) + 1
        if batch and all(
            c.tool in ro_tools and seen_calls.get((c.tool, c.arg.strip()), 0) >= 2
            for c in batch
        ):
            repeat_rounds += 1
        else:
            repeat_rounds = 0
        if repeat_rounds >= 3:
            if not _RAW_MODE:
                print(style("● Stopped repeated tool loop.", tcolor("muted")))
            stop_msg = "Stopped: repeated identical tool calls without progress. Try narrowing the request or specifying exact files."
            return stop_msg, thoughts, primed, _restore_chat_model(chat)
        next_prompt = "\n".join(results)
        if rollover_chars > 0 and client is not None and (chat_chars + len(next_prompt)) >= rollover_chars:
            if max_rollovers > 0 and rollover_count >= max_rollovers:
                next_prompt += (
                    "\n[NOTE] Context rollover limit reached. Stop calling tools and "
                    "answer the user directly with the information already gathered."
                )
            else:
                rollover_count += 1
                target_model = followup_model or model
                chat = client.start_chat(model=target_model)
                step_label = model_label(target_model, cfg)
                switched_to_followup = bool(followup_model and followup_model != model)
                _dbg.info("run_agent_turn: context rollover at %d chars -> fresh chat", chat_chars + len(next_prompt))
                chat_chars = 0
                sys_head = AGENT_SYSTEM_PROMPT.format(
                    cwd=os.getcwd(), rules_block=rules_block, skills_block=skills_block
                )
                recent_lines = []
                for item in (tool_log or [])[-8:]:
                    t_name = item.get("tool", "tool")
                    t_lbl = item.get("label", "")
                    t_det = str(item.get("detail", "")).strip()
                    if len(t_det) > 300:
                        t_det = t_det[:300] + "..."
                    recent_lines.append(f"- [{t_name}] {t_lbl}\n  {t_det}")
                recent_ctx = "\n".join(recent_lines) or "(none)"
                out_budget = min(12000, max(3000, rollover_chars // 3))
                latest_out = (
                    next_prompt[:out_budget] + "\n... [truncated for rollover budget]"
                    if len(next_prompt) > out_budget
                    else next_prompt
                )
                next_prompt = (
                    f"{sys_head}"
                    f"[CONTEXT ROLLOVER — FRESH CHAT]\n"
                    f"{_recent_conv_block()}"
                    f"Original task:\n{prompt[:1500]}\n\n"
                    f"Recent completed tool actions:\n{recent_ctx}\n\n"
                    f"Latest tool output:\n{latest_out}\n\n"
                    "Do NOT repeat tool calls already listed above. If you already have enough information, answer the user directly with NO tool tags; otherwise run only the remaining needed steps."
                )
                if not _RAW_MODE:
                    count_lbl = f"{rollover_count}/{max_rollovers}" if max_rollovers > 0 else f"{rollover_count}"
                    print(style(f"↻ Rolling over to fresh chat ({count_lbl})...", tcolor("muted")))
        if repeat_rounds == 2:
            next_prompt += (
                "\n[LOOP DETECTED] You repeated the same read/run commands. "
                "Do NOT emit any more tool tags — answer the user directly now using what you already have."
            )
        if (
            not switched_to_followup
            and client is not None
            and followup_model
            and followup_model != model
        ):
            chat = client.start_chat(metadata=getattr(chat, "metadata", None), model=followup_model)
            step_label = model_label(followup_model, cfg)
            switched_to_followup = True
        if check_interval > 0 and (steps // check_interval) > (prev_steps // check_interval):
            next_prompt += (
                f"\n[SELF-ASSESSMENT CHECKPOINT: {steps} tool calls completed in this turn. "
                "Briefly check whether you are stuck in a loop, repeating failing commands, or off-track. "
                "If something is wrong or blocked, stop emitting tool tags and explain the issue to the user; "
                "otherwise continue with the task.]"
            )

    print(style(f"● Reached agent_max_steps ({max_steps}).", tcolor("warn")))
    return reply, thoughts, primed, _restore_chat_model(chat)


async def run_oneshot_agent(
    cfg: dict,
    prompt: str,
    files: list[Path],
    model: str | None,
    verbose: bool = False,
    stream: bool = True,
    perm_mode: str = "ask",
) -> int:
    """Run a single task in agent mode and exit."""
    if model == "auto":
        model = resolve_auto_model(prompt, cfg, agent=True, has_files=bool(files))
    _dbg.debug("run_oneshot_agent: model=%s stream=%s perm=%s files=%d", model, stream, perm_mode, len(files))
    client = await create_client(cfg, verbose=verbose, auto_refresh=False)
    pending = list(files)
    attach_at_files(prompt, pending, announce=False)
    try:
        for attempt in range(2):
            chat = client.start_chat(model=model)
            try:
                await run_agent_turn(
                    chat,
                    prompt,
                    pending,
                    model_label(model, cfg),
                    stream,
                    cfg,
                    primed=False,
                    perm_mode=perm_mode,
                    client=client,
                    model=model,
                )
                return 0
            except Exception as exc:
                _dbg.warning("run_oneshot_agent: attempt=%d failed (%s)", attempt + 1, exc)
                if attempt == 0 and getattr(client, "_from_cache", False):
                    invalidate_session_cache()
                    try:
                        await client.close()
                    except Exception:
                        pass
                    client = await create_client(cfg, verbose=verbose, auto_refresh=False, use_cache=False)
                    continue
                _dbg.exception("run_oneshot_agent: fatal error")
                raise
    finally:
        await client.close()
    return 0


async def compact_chat(chat, cfg: dict) -> tuple[str, float]:
    """Summarize the active conversation so context can reset cleanly."""
    t0 = time.monotonic()
    spinner = Spinner("Compacting conversation...")
    spinner.start()
    try:
        resp = await chat.send_message(
            "Summarize our conversation so far concisely in bullet points: user goals, key findings, files/commands touched, and open next steps."
        )
        summary = (resp.text or "").strip()
    finally:
        await spinner.stop()
    return summary, max(0.1, time.monotonic() - t0)



_ELICIT_GROUP_RE = re.compile(
    r"<ElicitationsGroup\b([^>]*)>(.*?)(?:</ElicitationsGroup>|\Z)",
    re.DOTALL | re.IGNORECASE,
)
_ELICIT_ITEM_RE = re.compile(r"<Elicitation\b([^>]*)/?>", re.IGNORECASE)
_ELICIT_ATTR_RE = re.compile(r'(\w+)\s*=\s*"([^"]*)"')


def extract_elicitations(text: str) -> tuple[str, str, list[dict[str, str]]]:
    """Strip <ElicitationsGroup> and <Elicitation> tags outside code fences and return (cleaned_text, message, items)."""
    parts = text.split("```")
    message = ""
    items: list[dict[str, str]] = []

    for i in range(0, len(parts), 2):
        def _sub(m: re.Match) -> str:
            nonlocal message
            g_attrs = dict(_ELICIT_ATTR_RE.findall(m.group(1) or ""))
            if g_attrs.get("message") and not message:
                message = g_attrs["message"].strip()
            for im in _ELICIT_ITEM_RE.finditer(m.group(2) or ""):
                attrs = dict(_ELICIT_ATTR_RE.findall(im.group(1) or ""))
                label = (attrs.get("label") or "").strip()
                query = (attrs.get("query") or "").strip()
                if label and query:
                    items.append({"label": label, "query": query})
            return ""

        parts[i] = _ELICIT_GROUP_RE.sub(_sub, parts[i])
        parts[i] = _ELICIT_ITEM_RE.sub("", parts[i])

    cleaned = "```".join(parts)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, message, items


async def run_repl(
    cfg: dict,
    initial_files: list[Path],
    initial_model: str | None,
    verbose: bool = False,
    stream: bool = True,
    initial_prompt: str = "",
    agent: bool = False,
    perm_mode: str = "ask",
) -> int:
    """Run an interactive multi-turn chat session with agy-style UI and commands."""
    prompt_history = _load_prompt_history()
    spinner = Spinner("Connecting to Gemini...")
    spinner.start()
    try:
        client = await create_client(cfg, verbose=verbose)
    finally:
        await spinner.stop()

    current_model = initial_model
    pending_files = list(initial_files)
    chat = client.start_chat(model=None if current_model == "auto" else current_model)
    session_id = uuid.uuid4().hex[:8]
    session_title = ""
    turn_history: list[dict[str, str]] = []
    last_reply = ""
    last_thoughts = ""
    compacted_summary = ""
    agent_mode = agent
    plan_mode = False
    agent_primed = False
    tool_log: list[dict] = []
    global _WATCH_WAKE_QUEUE, _TURN_BUSY
    pending_elicitations: list[dict[str, str]] = []
    pending_elicit_msg: str = ""
    wake_queue: asyncio.Queue[str] = asyncio.Queue()
    _WATCH_WAKE_QUEUE = wake_queue
    global _TURN_BUSY
    _TURN_BUSY = False
    stop_event = asyncio.Event()

    async def _watcher_loop() -> None:
        global _ACTIVE_WATCH
        elapsed = 0.0
        last_w_id: int | None = None
        while not stop_event.is_set():
            w = _ACTIVE_WATCH
            if id(w) != last_w_id:
                last_w_id = id(w)
                elapsed = 0.0
            step = min(0.25, w.interval_sec) if w is not None else 0.25
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=step)
                return
            except asyncio.TimeoutError:
                pass
            w = _ACTIVE_WATCH
            if w is None or id(w) != last_w_id:
                continue
            elapsed += step
            if elapsed + 1e-6 < w.interval_sec:
                continue
            if _TURN_BUSY or _CONFIRM_ACTIVE:
                continue
            elapsed = 0.0
            w.fired_count += 1
            fired_prompt = f"[WATCH WAKEUP #{w.fired_count} | every {format_watch_interval(w.interval_sec)}] {w.prompt}"
            if not w.repeat:
                _ACTIVE_WATCH = None
                last_w_id = None
            await wake_queue.put(fired_prompt)

    watcher_task = asyncio.create_task(_watcher_loop())

    orig_stdout = sys.stdout
    screen_log = _ReplScreenLog(orig_stdout) if sys.stdout.isatty() else None
    if screen_log is not None:
        sys.stdout = screen_log

    print_repl_header(
        model_label(current_model, cfg),
        agent=agent_mode,
        perm_mode=perm_mode,
        plan_mode=plan_mode,
    )

    async def _replay_messages(msgs: list[dict]) -> None:
        replay_cfg = {**cfg, "typing_animation": False}
        for item in msgs:
            role = item.get("role", "")
            txt_msg = str(item.get("text") or "")
            if not txt_msg:
                continue
            if role == "user":
                print_divider()
                print_sent_prompt(txt_msg.splitlines() or [txt_msg])
                print_divider()
            elif role == "assistant":
                await render_reply(txt_msg, cfg=replay_cfg)

    resumed_sess = get_session(getattr(cfg, "_resume_session_id", None)) if False else None
    resume_id = os.environ.pop("GEM_RESUME_SESSION_ID", "").strip()
    if resume_id:
        r_sess = get_session(resume_id)
        if r_sess:
            if r_sess.get("cwd") and Path(r_sess["cwd"]).is_dir():
                os.chdir(r_sess["cwd"])
            raw_m = str(r_sess.get("model") or "").strip()
            if raw_m:
                current_model = resolve_model_arg(raw_m, cfg)
            chat = client.start_chat(
                metadata=r_sess["metadata"],
                model=None if current_model == "auto" else current_model,
            )
            session_id = r_sess["id"]
            session_title = r_sess.get("title", "")
            turn_history = [
                {"role": m.get("role", ""), "text": str(m.get("text") or "")}
                for m in (r_sess.get("messages") or [])
                if m.get("role") in ("user", "assistant") and m.get("text")
            ]
            print(
                style(
                    f"● Restarted & resumed {session_id}: {session_title} ({short_cwd(os.getcwd())})",
                    tcolor("accent"),
                )
            )
            if turn_history:
                await _replay_messages(turn_history)

    def _finish_turn_save(prompt_text: str = "", reply_text: str = "") -> None:
        nonlocal session_title
        if not session_title and prompt_text:
            session_title = prompt_text
        if prompt_text:
            turn_history.append({"role": "user", "text": prompt_text})
        if reply_text:
            turn_history.append({"role": "assistant", "text": reply_text})
        meta = getattr(chat, "metadata", None) or []
        if meta:
            upsert_session(
                session_id,
                session_title,
                model_label(current_model, cfg),
                os.getcwd(),
                meta,
                messages=turn_history,
            )

    async def _run_turn(raw_text: str) -> None:
        nonlocal client, chat, last_reply, last_thoughts, agent_primed, compacted_summary, pending_elicitations, pending_elicit_msg
        attach_at_files(raw_text, pending_files, announce=True)
        turn_model = (
            resolve_auto_model(raw_text, cfg, agent=agent_mode, has_files=bool(pending_files))
            if current_model == "auto"
            else current_model
        )
        if current_model == "auto":
            chat = client.start_chat(metadata=getattr(chat, "metadata", None), model=turn_model)
        turn_label = (
            f"Auto→{model_label(turn_model, cfg)}"
            if current_model == "auto"
            else model_label(current_model, cfg)
        )
        outbound = raw_text
        if compacted_summary:
            outbound = (
                f"[EARLIER CONVERSATION SUMMARY]\n{compacted_summary}\n\n" + outbound
            )
            compacted_summary = ""
        turn_files = list(pending_files)
        for attempt in range(2):
            try:
                if agent_mode:
                    last_reply, turn_thoughts, agent_primed, chat = await run_agent_turn(
                        chat,
                        outbound,
                        pending_files,
                        turn_label,
                        stream,
                        cfg,
                        agent_primed,
                        perm_mode=perm_mode,
                        plan_mode=plan_mode,
                        tool_log=tool_log,
                        client=client,
                        model=turn_model,
                        turn_history=turn_history,
                    )
                else:
                    last_reply, turn_thoughts = await send_repl_turn(
                        chat, outbound, pending_files, turn_label, stream, cfg=cfg
                    )
                    last_reply = _apply_watch_tags(last_reply)
                if getattr(getattr(client, "account_status", None), "name", "") == "UNAUTHENTICATED":
                    _dbg.warning("run_repl: silent UNAUTHENTICATED after turn; auto-refreshing browser cookies")
                    invalidate_session_cache()
                    if import_from_browser("auto", quiet=True) == 0:
                        new_cfg = load_config()
                        cfg.clear()
                        cfg.update(new_cfg)
                        try:
                            await client.close()
                        except Exception:
                            pass
                        try:
                            client = await create_client(
                                cfg,
                                verbose=False,
                                auto_refresh=True,
                                _allow_brave_retry=False,
                                use_cache=False,
                            )
                            chat = client.start_chat(
                                metadata=getattr(chat, "metadata", None),
                                model=None if turn_model == "auto" else turn_model,
                            )
                            if getattr(getattr(client, "account_status", None), "name", "") != "UNAUTHENTICATED":
                                print(
                                    style("● Refreshed expired browser cookies automatically.", tcolor("bullet_ok")),
                                    file=sys.stderr,
                                )
                        except Exception:
                            pass
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                acct_unauth = (
                    getattr(getattr(client, "account_status", None), "name", "")
                    == "UNAUTHENTICATED"
                )
                from_cache = bool(getattr(client, "_from_cache", False))
                is_api_err = isinstance(exc, (APIError, AuthError))
                if attempt == 0 and (acct_unauth or from_cache or is_api_err):
                    _dbg.warning(
                        "run_repl: recovering session (unauth=%s, cache=%s, err=%s)",
                        acct_unauth,
                        from_cache,
                        exc,
                    )
                    invalidate_session_cache()
                    import_from_browser("auto", quiet=True)
                    new_cfg = load_config()
                    cfg.clear()
                    cfg.update(new_cfg)
                    try:
                        await client.close()
                    except Exception:
                        pass
                    client = await create_client(
                        cfg,
                        verbose=False,
                        auto_refresh=True,
                        _allow_brave_retry=False,
                        use_cache=False,
                    )
                    if (
                        getattr(getattr(client, "account_status", None), "name", "")
                        == "UNAUTHENTICATED"
                    ):
                        pending_files.clear()
                        print(
                            style(
                                "● Session unauthenticated (cookies expired). Open gemini.google.com in your browser, then run /restart or: gem --from-browser",
                                tcolor("bullet_warn"),
                            ),
                            file=sys.stderr,
                        )
                        return
                    pending_files[:] = turn_files
                    chat = client.start_chat(
                        metadata=getattr(chat, "metadata", None),
                        model=None if turn_model == "auto" else turn_model,
                    )
                    continue
                pending_files.clear()
                if acct_unauth:
                    print(
                        style(
                            "● Session unauthenticated (cookies expired). Open gemini.google.com in your browser, then run /restart or: gem --from-browser",
                            tcolor("bullet_warn"),
                        ),
                        file=sys.stderr,
                    )
                else:
                    msg = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                    print(
                        style(
                            f"● Gemini API error: {msg} (try retrying or /new)",
                            tcolor("bullet_warn"),
                        ),
                        file=sys.stderr,
                    )
                return
        if turn_thoughts:
            last_thoughts = turn_thoughts
        cleaned_reply, elicit_msg, elicit_items = extract_elicitations(last_reply)
        pending_elicitations.clear()
        pending_elicit_msg = ""
        if elicit_items:
            pending_elicitations.extend(elicit_items)
            pending_elicit_msg = elicit_msg or "Options:"
        if cleaned_reply:
            last_reply = cleaned_reply
        _finish_turn_save(raw_text, last_reply)

    async def _run_turn_esc(raw_text: str) -> None:
        if not sys.stdin.isatty():
            await _run_turn(raw_text)
            return
        task = asyncio.create_task(_run_turn(raw_text))
        cancelled_by_esc = False

        if _IS_WIN:
            import msvcrt

            async def _watch_esc_win() -> None:
                nonlocal cancelled_by_esc
                while not task.done():
                    if not _CONFIRM_ACTIVE and msvcrt.kbhit():
                        ch = msvcrt.getwch()
                        if ch == "\x0f":
                            _toggle_expand()
                            continue
                        if ch == "\x1b":
                            cancelled_by_esc = True
                            task.cancel()
                            return
                    await asyncio.sleep(0.05)

            watcher = asyncio.create_task(_watch_esc_win())
            try:
                await task
            except asyncio.CancelledError:
                if cancelled_by_esc:
                    print(f"\n{style('●', tcolor('bullet_warn'))} {style('Stopped (Esc).', tcolor('muted'))}")
                else:
                    raise
            finally:
                watcher.cancel()
            return

        import select

        fd = sys.stdin.fileno()
        old_tty = termios.tcgetattr(fd)
        watch_tty = termios.tcgetattr(fd)
        watch_tty[3] &= ~(termios.ICANON | termios.ECHO | termios.IEXTEN)
        watch_tty[6][termios.VMIN] = 0
        watch_tty[6][termios.VTIME] = 0

        async def _watch_esc() -> None:
            nonlocal cancelled_by_esc
            while not task.done():
                if not _CONFIRM_ACTIVE:
                    r, _, _ = select.select([fd], [], [], 0)
                    if r:
                        ch = os.read(fd, 1)
                        if ch == b"\x0f":
                            _toggle_expand()
                            continue
                        if ch == b"\x1b":
                            r2, _, _ = select.select([fd], [], [], 0.02)
                            if not r2:
                                cancelled_by_esc = True
                                task.cancel()
                                return
                            os.read(fd, 8)
                await asyncio.sleep(0.05)

        watcher = asyncio.create_task(_watch_esc())
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, watch_tty)
            await task
        except asyncio.CancelledError:
            if cancelled_by_esc:
                print(f"\n{style('●', tcolor('bullet_warn'))} {style('Stopped (Esc).', tcolor('muted'))}")
            else:
                raise
        finally:
            watcher.cancel()
            termios.tcsetattr(fd, termios.TCSADRAIN, old_tty)

    expanded_view = False

    def _toggle_expand(inline: bool = False):
        nonlocal expanded_view
        expanded_view = not expanded_view
        if not expanded_view:
            out_lines = [style("● Collapsed tool/thought details.", tcolor("muted"))]
        else:
            out_lines = [style("● Expanded details:", tcolor("accent"))]
            if tool_log:
                for item in tool_log[-5:]:
                    t_name = item.get("tool", "tool")
                    t_lbl = item.get("label", "")
                    t_det = str(item.get("detail", "")).strip()
                    out_lines.append(style(f"  [{t_name}] {t_lbl}", tcolor("model")))
                    if t_det:
                        for dl in t_det.splitlines()[:25]:
                            out_lines.append("    " + dl)
            elif not last_thoughts.strip():
                out_lines.append(style("  (no tool output or thoughts recorded yet)", tcolor("muted")))
            if last_thoughts.strip():
                out_lines.append(style("  [thoughts]", tcolor("muted")))
                for tl in last_thoughts.strip().splitlines()[:20]:
                    out_lines.append("    " + tl)
        if not inline:
            print("\n" + "\n".join(out_lines))
        return expanded_view, out_lines

    def _cycle_perm_mode() -> str:
        nonlocal perm_mode
        idx = PERMISSION_MODES.index(perm_mode) if perm_mode in PERMISSION_MODES else 0
        perm_mode = PERMISSION_MODES[(idx + 1) % len(PERMISSION_MODES)]
        return perm_mode

    try:
        if initial_prompt:
            print_divider()
            print_sent_prompt([initial_prompt])
            print_divider()
            try:
                await _run_turn_esc(initial_prompt)
            except Exception as exc:
                print(style(f"Error: {exc}", "31"), file=sys.stderr)
            finally:
                _TURN_BUSY = False

        def _paste_image_into_queue() -> Path | None:
            img_p = paste_clipboard_image(cfg)
            if img_p is not None:
                pending_files.append(img_p)
            return img_p

        async def _next_repl_line() -> str:
            if not wake_queue.empty():
                return wake_queue.get_nowait()
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                stdin_task = asyncio.create_task(asyncio.to_thread(sys.stdin.readline))
                wake_task = asyncio.create_task(wake_queue.get())
                done, pending = await asyncio.wait(
                    {stdin_task, wake_task}, return_when=asyncio.FIRST_COMPLETED
                )
                for p_task in pending:
                    p_task.cancel()
                if wake_task in done and wake_task.exception() is None:
                    return wake_task.result()
                raw_ln = stdin_task.result()
                if not raw_ln:
                    raise EOFError
                return raw_ln.strip()

            loop = asyncio.get_running_loop()
            inp_fut: asyncio.Future[str] = loop.create_future()

            def _read_blocking() -> None:
                try:
                    val = read_repl_input(
                        perm_mode,
                        agent_mode,
                        plan_mode,
                        model_label(current_model, cfg),
                        os.getcwd(),
                        cfg=cfg,
                        history=prompt_history,
                        on_cycle_mode=_cycle_perm_mode,
                        on_toggle_expand=_toggle_expand,
                        on_resize_redraw=screen_log.replay if screen_log is not None else None,
                        on_paste=_paste_image_into_queue,
                        elicit_options=pending_elicitations or None,
                        elicit_message=pending_elicit_msg,
                    )
                    if not inp_fut.done():
                        loop.call_soon_threadsafe(inp_fut.set_result, val)
                except BaseException as exc:
                    if not inp_fut.done():
                        loop.call_soon_threadsafe(inp_fut.set_exception, exc)

            th = __import__("threading").Thread(target=_read_blocking, daemon=True)
            th.start()
            wake_task = asyncio.create_task(wake_queue.get())
            try:
                done, _ = await asyncio.wait(
                    {inp_fut, wake_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if wake_task in done and not wake_task.cancelled() and wake_task.exception() is None:
                    if not _IS_WIN:
                        try:
                            fd = sys.stdin.fileno()
                            termios.tcsetattr(fd, termios.TCSADRAIN, termios.tcgetattr(fd))
                        except Exception:
                            pass
                    w_msg = wake_task.result()
                    print(f"\r\033[2K{style('●', tcolor('accent'))} {style(w_msg, tcolor('muted'))}")
                    return w_msg
                wake_task.cancel()
                return await inp_fut
            finally:
                if not wake_task.done():
                    wake_task.cancel()

        while True:
            try:
                line = await _next_repl_line()
            except EOFError:
                print()
                break
            except KeyboardInterrupt:
                print()
                continue

            if not line:
                continue
            if pending_elicitations and line.strip().isdigit():
                pick = int(line.strip())
                if 1 <= pick <= len(pending_elicitations):
                    chosen = pending_elicitations[pick - 1]
                    pending_elicitations.clear()
                    pending_elicit_msg = ""
                    print(style(f"● Selected [{pick}]: {chosen['label']}", tcolor("accent")))
                    line = chosen["query"]
                else:
                    pending_elicitations.clear()
                    pending_elicit_msg = ""
            if line.startswith("\\"):
                line = "/" + line[1:]
            if line == "/rsume" or line.startswith("/rsume "):
                line = "/resume" + line[6:]
            elif line == "/agy-rsume" or line.startswith("/agy-rsume "):
                line = "/agy-resume" + line[10:]
            if line in ("/quit", "exit"):
                break
            if line in ("/help", "?"):
                print_repl_help(cfg)
                continue
            if line == "/usage":
                try:
                    if hasattr(client, "_fetch_usage_info"):
                        await client._fetch_usage_info()
                except Exception as exc:
                    print(style(f"● Usage refresh warning: {exc}", tcolor("warn")))
                print(
                    format_usage_report(
                        getattr(client, "usage_info", None),
                        getattr(client, "quotas", None),
                    )
                )
                continue
            if line.startswith("!") and len(line) > 1:
                shell_cmd = line[1:].strip()
                try:
                    rc, out_s, err_s, timed_out, detached = _run_shell_command(
                        shell_cmd,
                        timeout=float(cfg.get("agent_cmd_timeout", 30)),
                        gui_detach_sec=float(cfg.get("agent_gui_detach_sec", 2.5)),
                    )
                    out_txt = (out_s + (("\n" + err_s) if err_s else "")).strip()
                    if timed_out:
                        print(f"{style('●', tcolor('bullet_err'))} `!{shell_cmd}` timed out", file=sys.stderr)
                    elif detached:
                        print(f"{style('●', tcolor('bullet_ok'))} `!{shell_cmd}` {style('(background)', tcolor('muted'))}")
                    else:
                        mark = style("●", tcolor("bullet_ok") if rc == 0 else tcolor("bullet_err"))
                        print(f"{mark} `!{shell_cmd}` {style(f'(exit={rc})', tcolor('muted'))}")
                    if out_txt:
                        print(out_txt[: int(cfg.get("agent_output_chars", 8000))])
                except Exception as exc:
                    print(f"{style('●', tcolor('bullet_err'))} {exc}", file=sys.stderr)
                continue
            if line == "/clear":
                if screen_log is not None:
                    screen_log.clear()
                sys.stdout.write("\033[2J\033[3J\033[H")
                sys.stdout.flush()
                print_repl_header(
                    model_label(current_model, cfg),
                    agent=agent_mode,
                    perm_mode=perm_mode,
                    plan_mode=plan_mode,
                )
                continue
            if line == "/watch" or line.startswith("/watch "):
                raw_w = line[6:].strip() if line.startswith("/watch ") else ""
                try:
                    is_off, sec, w_prompt, w_rep = parse_watch_args(raw_w)
                except ValueError as exc:
                    print(style(f"● {exc}", tcolor("warn")))
                    continue
                if not raw_w or raw_w.lower() in ("status", "info"):
                    print(style(f"● {get_watch_status()}", tcolor("accent")))
                    continue
                msg_w = set_watch_state(sec, prompt=w_prompt, repeat=w_rep, off=is_off)
                print(style(f"● {msg_w}", tcolor("accent")))
                continue
            if line == "/copy":
                try:
                    copy_to_clipboard(last_reply)
                except Exception as exc:
                    print(style(f"Copy failed: {exc}", "31"), file=sys.stderr)
                continue
            if line == "/agent":
                agent_mode = not agent_mode
                agent_primed = False
                chat = client.start_chat(model=current_model)
                session_id = uuid.uuid4().hex[:8]
                session_title = ""
                pending_files.clear()
                state = "ON (new chat)" if agent_mode else "OFF (new chat)"
                print(style(f"● Agent mode {state}.", "2"))
                continue
            if line == "/yolo":
                perm_mode = "ask" if perm_mode == "yolo" else "yolo"
                msg = (
                    "● Mode: yolo (auto-approve edits and commands)"
                    if perm_mode == "yolo"
                    else "● Mode: ask (confirm edits and commands)"
                )
                print(style(msg, "33" if perm_mode == "yolo" else "2"))
                continue
            if line == "/mode" or line.startswith("/mode "):
                parts = line.split(maxsplit=1)
                if len(parts) < 2 or not parts[1].strip():
                    idx = PERMISSION_MODES.index(perm_mode) if perm_mode in PERMISSION_MODES else 0
                    perm_mode = PERMISSION_MODES[(idx + 1) % len(PERMISSION_MODES)]
                else:
                    choice = parts[1].strip().lower()
                    if choice not in PERMISSION_MODES:
                        print(f"Valid modes: {', '.join(PERMISSION_MODES)}")
                        continue
                    perm_mode = choice
                print(style(f"● Permission mode: {perm_mode}", "36"))
                continue
            if line == "/plan":
                plan_mode = not plan_mode
                msg = (
                    "● Plan mode ON (read-only: run/write/edit blocked)"
                    if plan_mode
                    else "● Plan mode OFF (normal tool permissions restored)"
                )
                print(style(msg, tcolor("bullet_warn") if plan_mode else tcolor("muted")))
                continue
            if line == "/settings":
                prev_model, prev_agent = current_model, agent_mode
                current_model, perm_mode, agent_mode, plan_mode = run_settings_menu(
                    cfg, current_model, perm_mode, agent_mode, plan_mode
                )
                if current_model != prev_model or agent_mode != prev_agent:
                    agent_primed = False
                    chat = client.start_chat(model=current_model)
                    session_id = uuid.uuid4().hex[:8]
                    session_title = ""
                    pending_files.clear()
                continue
            if line == "/theme" or line.startswith("/theme "):
                parts = line.split(maxsplit=1)
                if len(parts) < 2 or not parts[1].strip():
                    theme_list = list(THEMES.keys())
                    idx = theme_list.index(ACTIVE_THEME) if ACTIVE_THEME in theme_list else 0
                    chosen = set_theme(theme_list[(idx + 1) % len(theme_list)])
                else:
                    choice = parts[1].strip().lower()
                    if choice not in THEMES:
                        print(f"Valid themes: {', '.join(THEMES.keys())}")
                        continue
                    chosen = set_theme(choice)
                cfg["theme"] = chosen
                save_config(cfg)
                print(style(f"● Theme: {chosen}", tcolor("accent")))
                continue
            if line == "/diff":
                proc = subprocess.run(
                    ["git", "diff", "--stat"],
                    capture_output=True,
                    text=True,
                )
                if proc.returncode != 0:
                    print(style("Not inside a git repository.", tcolor("muted")))
                    continue
                stat = proc.stdout.strip()
                full_diff = subprocess.run(
                    ["git", "diff"], capture_output=True, text=True
                ).stdout.strip()
                if not stat and not full_diff:
                    print(style("● Working tree clean (no unstaged diff).", tcolor("muted")))
                else:
                    if stat:
                        print(stat)
                    if full_diff:
                        print(full_diff[:6000])
                continue
            if line == "/context":
                rules = load_context_rules(cfg, os.getcwd())
                print(
                    f"{style('● Session context', tcolor('heading'))}\n"
                    f"  Model:      {model_label(current_model, cfg)}\n"
                    f"  Mode:       {perm_mode} · {'plan' if plan_mode else ('agent' if agent_mode else 'chat')}\n"
                    f"  Directory:  {short_cwd(os.getcwd())}\n"
                    f"  Rules:      {len(rules)} chars (GEMINI.md / AGENTS.md)\n"
                    f"  Files:      {len(pending_files)} pending\n"
                    f"  Tool calls: {len(tool_log)} recorded"
                )
                continue
            if line == "/init":
                target = Path(os.getcwd()) / "GEMINI.md"
                if target.exists():
                    print(style(f"● {target.name} already exists.", tcolor("bullet_warn")))
                else:
                    target.write_text(
                        "# Project Context\n\n"
                        "## Overview\n- Describe this project briefly.\n\n"
                        "## Commands\n- Build / test commands here.\n",
                        encoding="utf-8",
                    )
                    print(style(f"● Created {target}", tcolor("bullet_ok")))
                continue
            if line == "/compact":
                if not getattr(chat, "metadata", None):
                    print(style("Nothing to compact yet.", "2"))
                    continue
                try:
                    summary, dt = await compact_chat(chat, cfg)
                    chat = client.start_chat(model=current_model)
                    session_id = uuid.uuid4().hex[:8]
                    session_title = ""
                    agent_primed = False
                    compacted_summary = summary
                    print_centered_banner(
                        "Conversation compacted",
                        f"summary {len(summary)} chars · took {dt:.1f}s",
                    )
                except Exception as exc:
                    print(style(f"Compact failed: {exc}", "31"), file=sys.stderr)
                continue
            if line == "/sessions":
                sessions = load_sessions()
                if not sessions:
                    print(style("No saved sessions yet.", "2"))
                    continue
                for idx, sess in enumerate(sessions, 1):
                    meta_info = f"({sess.get('model')} · {sess.get('updated')})"
                    print(
                        f"  {style(str(idx), '36')}. {sess.get('id')}  "
                        f"{sess.get('title')}  "
                        f"{style(meta_info, '2')}"
                    )
                continue
            if line == "/resume" or line.startswith("/resume "):
                parts = line.split(maxsplit=1)
                selector = parts[1].strip() if len(parts) > 1 else None
                if selector:
                    sess = get_session(selector)
                else:
                    sessions = load_sessions()
                    if not sessions:
                        print(style("No saved gem sessions yet.", tcolor("muted")))
                        continue
                    rows = [
                        (s.get("title") or s.get("id", ""), f"{s.get('model')} · {s.get('updated')}")
                        for s in sessions
                    ]
                    picked = run_picker_menu("Resume gem session", rows)
                    if picked is None:
                        print(style("● Resume cancelled.", tcolor("muted")))
                        continue
                    sess = sessions[picked]
                if not sess:
                    print(style("Session not found.", tcolor("bullet_warn")))
                    continue
                if sess.get("cwd") and Path(sess["cwd"]).is_dir():
                    os.chdir(sess["cwd"])
                raw_sess_model = str(sess.get("model") or "").strip()
                if raw_sess_model:
                    current_model = resolve_model_arg(raw_sess_model, cfg)
                chat = client.start_chat(metadata=sess["metadata"], model=current_model)
                session_id = sess["id"]
                session_title = sess.get("title", "")
                turn_history = [
                    {"role": m.get("role", ""), "text": str(m.get("text") or "")}
                    for m in (sess.get("messages") or [])
                    if m.get("role") in ("user", "assistant") and m.get("text")
                ]
                agent_primed = False
                pending_files.clear()
                if screen_log is not None:
                    screen_log.clear()
                sys.stdout.write("\033[2J\033[3J\033[H")
                sys.stdout.flush()
                print_repl_header(
                    model_label(current_model, cfg),
                    agent=agent_mode,
                    perm_mode=perm_mode,
                    plan_mode=plan_mode,
                )
                print(
                    style(
                        f"● Resumed {session_id}: {session_title} ({short_cwd(os.getcwd())})",
                        tcolor("accent"),
                    )
                )
                if turn_history:
                    await _replay_messages(turn_history)
                continue
            if line == "/restart":
                if not session_title:
                    session_title = "Restarted session"
                _finish_turn_save("", "")
                if screen_log is not None:
                    sys.stdout = orig_stdout
                _save_prompt_history(prompt_history)
                os.environ["GEM_RESUME_SESSION_ID"] = session_id
                try:
                    await client.close()
                except Exception:
                    pass
                argv = [sys.executable, *sys.argv]
                os.execv(sys.executable, argv)
            if line == "/agy-resume":
                agy_list = list_agy_sessions(limit=15)
                if not agy_list:
                    print(style("No agy CLI conversations found.", tcolor("muted")))
                    continue
                rows = [(s["title"], f"{s['id']} · {s['updated']}") for s in agy_list]
                picked = run_picker_menu("Resume agy CLI conversation", rows)
                if picked is None:
                    print(style("● Resume cancelled.", tcolor("muted")))
                    continue
                chosen_agy = agy_list[picked]
                ctx_txt = load_agy_context(chosen_agy["path"], max_chars=int(cfg.get("context_max_chars", 6000)))
                chat = client.start_chat(model=current_model)
                session_id = uuid.uuid4().hex[:8]
                session_title = f"[agy] {chosen_agy['title']}"
                agent_primed = False
                pending_files.clear()
                compacted_summary = ctx_txt
                print(
                    style(
                        f"● Resumed agy chat {chosen_agy['id']}: {chosen_agy['title']} ({len(ctx_txt)} chars loaded)",
                        tcolor("accent"),
                    )
                )
                continue
            if line == "/cd" or line.startswith("/cd "):
                parts = line.split(maxsplit=1)
                target = Path(parts[1].strip()).expanduser() if len(parts) > 1 else Path.home()
                if not target.is_dir():
                    print(style(f"Not a directory: {target}", "31"), file=sys.stderr)
                    continue
                os.chdir(target)
                agent_primed = False
                print(style(f"● Working directory: {short_cwd(os.getcwd())}", "2"))
                continue
            if line == "/thoughts" or line.startswith("/thoughts "):
                parts = line.split(maxsplit=1)
                arg = parts[1].strip().lower() if len(parts) > 1 else ""
                if arg in ("on", "off"):
                    cfg["show_thoughts_preview"] = arg == "on"
                    print(style(f"● Thoughts preview {arg.upper()}.", "2"))
                elif last_thoughts.strip():
                    print(style("─── Last thoughts ───", "2"))
                    print(last_thoughts.strip())
                else:
                    print(style("No thoughts recorded for the last turn.", "2"))
                continue
            if line == "/expand":
                if not tool_log:
                    print(style("No tool output to expand yet.", "2"))
                    continue
                last_item = tool_log[-1]
                print(style(f"─── {last_item['tool']}: {last_item['label']} ───", "2"))
                print(last_item["detail"] or "(empty)")
                continue
            if line == "/new":
                chat = client.start_chat(model=None if current_model == "auto" else current_model)
                session_id = uuid.uuid4().hex[:8]
                session_title = ""
                compacted_summary = ""
                agent_primed = False
                pending_files.clear()
                if screen_log is not None:
                    screen_log.clear()
                sys.stdout.write("\033[2J\033[3J\033[H")
                sys.stdout.flush()
                print_repl_header(
                    model_label(current_model, cfg),
                    agent=agent_mode,
                    perm_mode=perm_mode,
                    plan_mode=plan_mode,
                )
                print(style("● Started a new chat.", "2"))
                continue
            if line == "/model" or line.startswith("/model "):
                parts = line.split(maxsplit=1)
                if len(parts) < 2 or not parts[1].strip():
                    aliases = ", ".join(sorted(merged_aliases(cfg).keys()))
                    print(
                        f"Current model: {model_label(current_model, cfg)} "
                        f"({current_model or 'default'}). Aliases: {aliases}"
                    )
                    continue
                current_model = resolve_model_arg(parts[1], cfg)
                chat = client.start_chat(model=None if current_model == "auto" else current_model)
                session_id = uuid.uuid4().hex[:8]
                session_title = ""
                agent_primed = False
                pending_files.clear()
                if screen_log is not None:
                    screen_log.clear()
                sys.stdout.write("\033[2J\033[3J\033[H")
                sys.stdout.flush()
                print_repl_header(
                    model_label(current_model, cfg),
                    agent=agent_mode,
                    perm_mode=perm_mode,
                    plan_mode=plan_mode,
                )
                print(style(f"● Switched to {model_label(current_model, cfg)} (new chat).", "2"))
                continue
            if line == "/file" or line.startswith("/file "):
                parts = line.split(maxsplit=1)
                if len(parts) < 2 or not parts[1].strip():
                    print("Usage: /file <path>")
                    continue
                try:
                    pending_files.extend(validate_files([parts[1].strip()]))
                    print(style(f"● Queued {len(pending_files)} file(s) for next message.", "2"))
                except FileNotFoundError as exc:
                    print(style(str(exc), "31"), file=sys.stderr)
                continue
            if line == "/files" or line.startswith("/files "):
                arg = line.split(maxsplit=1)[1].strip().lower() if " " in line else ""
                if arg == "clear":
                    pending_files.clear()
                    print(style("● Cleared queued attachments.", "2"))
                elif not pending_files:
                    print(style("No queued attachments.", "2"))
                else:
                    for idx, fp in enumerate(pending_files, 1):
                        sz = fp.stat().st_size if fp.exists() else 0
                        print(f"  {idx}. {fp} ({sz // 1024 or 1} KB)")
                continue
            if line == "/paste":
                img_p = paste_clipboard_image(cfg)
                if img_p is None:
                    print(style("No image found in clipboard.", "33"))
                else:
                    pending_files.append(img_p)
                    print(style(f"● Attached clipboard image ({img_p.name}) · {len(pending_files)} queued.", tcolor("accent")))
                continue
            if line.startswith("/compare") or line.startswith("/multi"):
                rest = line.split(maxsplit=1)[1].strip() if " " in line else ""
                if not rest:
                    print("Usage: /compare [m1,m2 ::] <prompt>")
                    continue
                if "::" in rest:
                    m_part, q_part = rest.split("::", 1)
                    raw_models = [x.strip() for x in m_part.split(",") if x.strip()]
                    q_prompt = q_part.strip()
                else:
                    raw_models = list(cfg.get("compare_models") or ["lite", "helium", "neon"])
                    q_prompt = rest
                if not q_prompt:
                    print("Usage: /compare [m1,m2 ::] <prompt>")
                    continue
                attach_at_files(q_prompt, pending_files, announce=True)
                last_reply = await run_compare(client, q_prompt, raw_models, pending_files, cfg)
                continue

            _TURN_BUSY = True
            try:
                await _run_turn_esc(line)
            except Exception as exc:
                print(style(f"Error: {exc}", "31"), file=sys.stderr)
    finally:
        stop_event.set()
        _ACTIVE_WATCH = None
        try:
            await asyncio.wait_for(watcher_task, timeout=1.0)
        except Exception:
            watcher_task.cancel()
        if screen_log is not None:
            sys.stdout = orig_stdout
        _save_prompt_history(prompt_history)
        await client.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="gem",
        description="Lightweight Gemini Web CLI using browser cookies (~40 MB RAM).",
    )
    parser.add_argument("prompt", nargs="*", help="Prompt text (omit for interactive chat).")
    parser.add_argument("-m", "--model", help="Model name or alias (e.g. pro, flash, lite).")
    parser.add_argument("-f", "--file", action="append", default=[], help="Attach a file (repeatable).")
    parser.add_argument("--setup", action="store_true", help="Configure Gemini Web cookies.")
    parser.add_argument(
        "--from-browser",
        nargs="?",
        const="auto",
        default=None,
        metavar="BROWSER",
        help="Import Gemini Web cookies from any browser (auto, chrome, edge, firefox, brave, chromium, vivaldi, opera, librewolf, safari, arc).",
    )
    parser.add_argument("--from-brave", action="store_true", help="Import Gemini Web cookies from Brave (alias for --from-browser brave).")
    parser.add_argument("--models", action="store_true", help="List known models and exit.")
    parser.add_argument("-i", "--interactive", action="store_true", help="Stay in interactive chat (even after an initial prompt).")
    parser.add_argument("-a", "--agent", action="store_true", help="Enable tool-execution agent loop (on by default in interactive/TTY sessions).")
    parser.add_argument("--no-agent", action="store_true", help="Disable local tool-execution agent loop.")
    parser.add_argument(
        "--mode",
        choices=list(PERMISSION_MODES),
        help="Tool permission mode: ask, accept-edits, or yolo.",
    )
    parser.add_argument("--yolo", action="store_true", help="Auto-approve agent tool calls (same as --mode yolo).")
    parser.add_argument("--no-stream", action="store_true", help="Wait for the full reply instead of streaming.")
    parser.add_argument("--compare", metavar="MODELS", help="Query comma-separated models in parallel (e.g. lite,helium,neon).")
    parser.add_argument("--multi", action="store_true", help="Query default compare_models in parallel.")
    parser.add_argument("--raw", action="store_true", help="Plain text output without spinner, ANSI colors, or tool progress UI.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Show gemini_webapi debug/info logs.")
    return parser


def resolve_permission_mode(args, cfg: dict) -> str:
    """Resolve initial permission mode from CLI flags and config."""
    if args.yolo:
        return "yolo"
    if args.mode:
        return args.mode
    if cfg.get("agent_auto_approve", False):
        return "yolo"
    configured = str(cfg.get("permission_mode", "ask")).strip().lower()
    return configured if configured in PERMISSION_MODES else "ask"


def main() -> int:
    """CLI entrypoint."""
    _enable_windows_vt()
    parser = build_parser()
    args = parser.parse_args()

    setup_debug_logging(verbose=args.verbose)
    _dbg.debug(
        "gem start: pid=%d raw=%s verbose=%s compare=%s multi=%s files=%d",
        os.getpid(),
        bool(args.raw or os.environ.get("GEM_RAW") == "1"),
        args.verbose,
        args.compare,
        args.multi,
        len(args.file),
    )

    if args.from_browser is not None:
        return import_from_browser(args.from_browser)
    if args.from_brave:
        return import_from_brave()
    if args.setup:
        return run_setup()
    if args.models:
        print_models(load_config())
        return 0

    try:
        files = validate_files(args.file)
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    global _RAW_MODE
    _RAW_MODE = bool(args.raw or os.environ.get("GEM_RAW") == "1")

    cfg = load_config()
    set_theme(cfg.get("theme"))
    model = resolve_model_arg(args.model if args.model is not None else cfg.get("default_model"), cfg)

    piped = ""
    if not sys.stdin.isatty():
        piped = sys.stdin.read().strip()

    cli_prompt = " ".join(args.prompt).strip()
    if cli_prompt and piped:
        prompt = f"{cli_prompt}\n\n{piped}"
    else:
        prompt = cli_prompt or piped

    use_stream = bool(cfg.get("stream", True)) and not args.no_stream
    perm_mode = resolve_permission_mode(args, cfg)
    _casual_oneshot = False
    if prompt and not args.interactive and not args.agent and not args.no_agent and not files:
        _low_p = prompt.lower().strip()
        _task_cues = (
            "run ", "bash", "file", "read", "write", "edit", "create", "build",
            "fix", "make", "open", "list", "check", "find", "search", "delete",
            "install", "move", "sort", "test", "debug", "git", "code", "script",
            "app", "gui", "python", "http", "ssh", "@", "/", "./", "~/", "`",
        )
        if len(_low_p) < 60 and not any(c in _low_p for c in _task_cues):
            _casual_oneshot = True
    use_agent = (
        False
        if (args.no_agent or _casual_oneshot)
        else (
            True
            if args.agent
            else bool(cfg.get("agent_default", True) and (not prompt or args.interactive or sys.stdout.isatty()))
        )
    )
    try:
        if prompt and not args.interactive:
            if args.compare or args.multi:
                raw_models = (
                    [x.strip() for x in args.compare.split(",") if x.strip()]
                    if args.compare
                    else list(cfg.get("compare_models") or ["lite", "helium", "neon"])
                )
                attach_at_files(prompt, files, announce=False)

                async def _run_cmp() -> int:
                    client = await create_client(cfg, verbose=args.verbose, auto_refresh=False)
                    try:
                        await run_compare(client, prompt, raw_models, files, cfg)
                        return 0
                    finally:
                        await client.close()

                return asyncio.run(_run_cmp())
            if use_agent:
                return asyncio.run(
                    run_oneshot_agent(
                        cfg,
                        prompt,
                        files,
                        model,
                        verbose=args.verbose,
                        stream=use_stream,
                        perm_mode=perm_mode,
                    )
                )
            attach_at_files(prompt, files, announce=False)
            return asyncio.run(
                run_oneshot(cfg, prompt, files, model, verbose=args.verbose, stream=use_stream)
            )
        return asyncio.run(
            run_repl(
                cfg,
                files,
                model,
                verbose=args.verbose,
                stream=use_stream,
                initial_prompt=prompt,
                agent=use_agent,
                perm_mode=perm_mode,
            )
        )
    except SystemExit:
        raise
    except Exception:
        _dbg.exception("Unhandled error in main")
        raise


if __name__ == "__main__":
    raise SystemExit(main())
