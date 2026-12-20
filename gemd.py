"""Lightweight auto-idle warm HTTP/3 daemon for gem_cli_v2."""

import asyncio
import json
import os
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gem_cli_v2

CACHE_DIR = Path.home() / ".cache" / "gemini-web"
SOCK_PATH = CACHE_DIR / "gemd.sock"
PID_PATH = CACHE_DIR / "gemd.pid"


class GemDaemon:
    """Holds one warm GeminiClient with HTTP/3 and auto-exits when idle."""

    def __init__(self) -> None:
        self.cfg = gem_cli_v2.load_config()
        self.idle_timeout = max(30.0, float(self.cfg.get("daemon_idle_timeout", 300)))
        self.client = None
        self.lock = asyncio.Lock()
        self.last_used = time.monotonic()
        self.stop_event = asyncio.Event()
        self.server: asyncio.Server | None = None

    async def _ensure_client(self, use_cache: bool = True):
        acct_status = getattr(getattr(self.client, "account_status", None), "name", "")
        if (
            self.client is not None
            and getattr(self.client, "_running", False)
            and acct_status != "UNAUTHENTICATED"
        ):
            return self.client
        if self.client is not None:
            try:
                await self.client.close()
            except Exception:
                pass
            self.client = None
        self.cfg = gem_cli_v2.load_config()
        client = await gem_cli_v2.create_client(
            self.cfg, verbose=False, auto_refresh=False, use_cache=use_cache
        )
        if getattr(getattr(client, "account_status", None), "name", "") == "UNAUTHENTICATED":
            gem_cli_v2.invalidate_session_cache()
            if gem_cli_v2.import_from_browser("auto", quiet=True) == 0:
                try:
                    await client.close()
                except Exception:
                    pass
                self.cfg = gem_cli_v2.load_config()
                client = await gem_cli_v2.create_client(
                    self.cfg,
                    verbose=False,
                    auto_refresh=True,
                    _allow_brave_retry=False,
                    use_cache=False,
                )
        gem_cli_v2._patch_skip_extra_rpcs(client)
        gem_cli_v2._install_stream_tool_flag(
            client, use_http3=bool(self.cfg.get("http3", True))
        )
        self.client = client
        return client

    async def _reset_client(self) -> None:
        if self.client is not None:
            try:
                await self.client.close()
            except Exception:
                pass
            self.client = None
        gem_cli_v2.invalidate_session_cache()

    async def _send_line(self, writer: asyncio.StreamWriter, obj: dict) -> None:
        writer.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        await writer.drain()

    async def _handle_prompt(self, writer: asyncio.StreamWriter, req: dict) -> None:
        prompt = str(req.get("prompt") or "")
        raw_files = req.get("files") or None
        files = [str(f) for f in raw_files] if raw_files else None
        raw_model = req.get("model") or self.cfg.get("default_model")
        model = gem_cli_v2.resolve_model_arg(raw_model, self.cfg)
        if model == "auto":
            model = gem_cli_v2.resolve_auto_model(
                prompt, self.cfg, agent=False, has_files=bool(files)
            )

        async with self.lock:
            self.last_used = time.monotonic()
            t0 = time.monotonic()
            for attempt in range(2):
                emitted = False
                try:
                    client = await self._ensure_client(use_cache=(attempt == 0))
                    parts: list[str] = []
                    last_text = ""
                    async for chunk in client.generate_content_stream(
                        prompt, files=files, model=model, current_retry=1
                    ):
                        delta = chunk.text_delta or ""
                        if delta:
                            parts.append(delta)
                            emitted = True
                            await self._send_line(
                                writer, {"type": "delta", "text": delta}
                            )
                        if chunk.text:
                            last_text = chunk.text
                    final_text = last_text or "".join(parts)
                    self.last_used = time.monotonic()
                    await self._send_line(
                        writer,
                        {
                            "type": "done",
                            "text": final_text,
                            "elapsed": round(time.monotonic() - t0, 3),
                        },
                    )
                    return
                except Exception as exc:
                    if attempt == 0 and not emitted:
                        await self._reset_client()
                        continue
                    self.last_used = time.monotonic()
                    await self._send_line(
                        writer, {"type": "error", "message": str(exc)}
                    )
                    return

    async def handle_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not raw:
                return
            req = json.loads(raw.decode("utf-8", "replace"))
            cmd = req.get("cmd")
            if cmd == "ping":
                await self._send_line(writer, {"type": "pong", "pid": os.getpid()})
                return
            if cmd == "stop":
                await self._send_line(writer, {"type": "stopped", "pid": os.getpid()})
                self.stop_event.set()
                return
            if "prompt" in req:
                await self._handle_prompt(writer, req)
                return
            await self._send_line(writer, {"type": "error", "message": "unknown request"})
        except Exception as exc:
            try:
                await self._send_line(writer, {"type": "error", "message": str(exc)})
            except Exception:
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _idle_watchdog(self) -> None:
        while not self.stop_event.is_set():
            await asyncio.sleep(10.0)
            if (
                not self.lock.locked()
                and (time.monotonic() - self.last_used) >= self.idle_timeout
            ):
                self.stop_event.set()
                break

    async def run(self) -> int:
        if os.name == "nt" or not hasattr(asyncio, "start_unix_server"):
            print("gemd requires Unix domain sockets (not supported on Windows).", file=sys.stderr)
            return 1
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        if SOCK_PATH.exists():
            SOCK_PATH.unlink(missing_ok=True)

        self.server = await asyncio.start_unix_server(
            self.handle_conn, path=str(SOCK_PATH)
        )
        if os.name != "nt":
            os.chmod(SOCK_PATH, 0o600)
        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.stop_event.set)
            except NotImplementedError:
                pass

        # Pre-warm client right after socket is ready so first request is fast.
        async def _prewarm() -> None:
            async with self.lock:
                try:
                    await self._ensure_client(use_cache=True)
                except Exception:
                    pass

        prewarm_task = asyncio.create_task(_prewarm())
        watchdog_task = asyncio.create_task(self._idle_watchdog())
        try:
            await self.stop_event.wait()
        finally:
            prewarm_task.cancel()
            watchdog_task.cancel()
            if self.server is not None:
                self.server.close()
                try:
                    await self.server.wait_closed()
                except Exception:
                    pass
            if self.client is not None:
                try:
                    await self.client.close()
                except Exception:
                    pass
            SOCK_PATH.unlink(missing_ok=True)
            PID_PATH.unlink(missing_ok=True)
        return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(GemDaemon().run()))
