"""Unified launcher for GSP: media_server, cloudflared tunnel, and main app."""
from __future__ import annotations

import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser

import database

_TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
_DEFAULT_CLOUDFLARED_PATHS = (
    shutil.which("cloudflared"),
    r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
    r"C:\Program Files\cloudflared\cloudflared.exe",
)


def _is_port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def _find_cloudflared() -> str | None:
    for candidate in _DEFAULT_CLOUDFLARED_PATHS:
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


def _start_media_server(host: str, media_port: int, env: dict[str, str]) -> subprocess.Popen | None:
    if _is_port_open(host, media_port):
        print(f"[INFO] Media server already listening on http://{host}:{media_port}")
        return None
    print(f"[INFO] Starting isolated media server on http://{host}:{media_port} ...")
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "media_server:media_app", "--host", host, "--port", str(media_port)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.STDOUT,
    )


def _start_cloudflared(host: str, media_port: int, timeout_s: float = 20.0) -> tuple[subprocess.Popen | None, str]:
    exe = _find_cloudflared()
    if not exe:
        print("[WARN] cloudflared.exe not found. Facebook & YouTube work normally; Instagram Reels needs a public HTTPS tunnel.")
        return None, ""

    print(f"[INFO] Starting Cloudflare quick tunnel for http://{host}:{media_port} ...")
    proc = subprocess.Popen(
        [exe, "tunnel", "--url", f"http://{host}:{media_port}", "--no-autoupdate"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    found_event = threading.Event()
    result = {"url": ""}

    def _drain_output() -> None:
        if not proc.stdout:
            return
        for line in proc.stdout:
            if not result["url"]:
                match = _TUNNEL_URL_RE.search(line)
                if match:
                    result["url"] = match.group(0)
                    found_event.set()

    threading.Thread(target=_drain_output, daemon=True).start()
    found_event.wait(timeout=timeout_s)
    tunnel_url = result["url"]

    if tunnel_url:
        print(f"[OK] Public media tunnel ready: {tunnel_url}")
    else:
        print("[WARN] Timed out waiting for Cloudflare tunnel URL. Instagram Reels may fail until tunnel is ready.")
    return proc, tunnel_url


def _terminate_proc(proc: subprocess.Popen | None, name: str) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    print(f"[INFO] Stopped {name}.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Start GSP main app, media server, and optional cloudflared tunnel.")
    parser.add_argument("--app-port", type=int, required=True)
    parser.add_argument("--media-port", type=int, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    env = os.environ.copy()
    media_proc = None
    tunnel_proc = None
    app_proc = None
    updated_db_tunnel = False

    try:
        media_proc = _start_media_server(args.host, args.media_port, env)
        time.sleep(0.8)

        tunnel_url = (env.get("GSP_PUBLIC_MEDIA_BASE_URL") or "").strip().rstrip("/")
        if tunnel_url:
            print(f"[INFO] Using explicit GSP_PUBLIC_MEDIA_BASE_URL={tunnel_url}")
        else:
            tunnel_proc, tunnel_url = _start_cloudflared(args.host, args.media_port)
            if tunnel_url:
                database.set_setting("public_media_base_url", tunnel_url)
                env["GSP_PUBLIC_MEDIA_BASE_URL"] = tunnel_url
                updated_db_tunnel = True

        app_url = f"http://{args.host}:{args.app_port}"
        print()
        print(f"Starting GSP server on {app_url} ...")
        print(f"Database: {database.get_db_path()}")
        print("Press Ctrl+C in this window to stop all GSP servers.")
        print()

        if _is_port_open(args.host, args.app_port):
            print(f"[INFO] GSP server already listening on {app_url}")
            if not args.no_browser:
                webbrowser.open(app_url)
            return 0

        uvicorn_cmd = [sys.executable, "-m", "uvicorn", "main:app", "--host", args.host, "--port", str(args.app_port)]
        if args.app_port == 8088:
            uvicorn_cmd.append("--reload")
        app_proc = subprocess.Popen(
            uvicorn_cmd,
            env=env,
        )

        if not args.no_browser:
            time.sleep(1.5)
            webbrowser.open(app_url)

        return app_proc.wait()
    except KeyboardInterrupt:
        print("\n[INFO] Shutting down GSP servers...")
        return 0
    finally:
        _terminate_proc(app_proc, "GSP main server")
        _terminate_proc(tunnel_proc, "cloudflared tunnel")
        _terminate_proc(media_proc, "GSP media server")
        if updated_db_tunnel:
            try:
                database.set_setting("public_media_base_url", "")
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
