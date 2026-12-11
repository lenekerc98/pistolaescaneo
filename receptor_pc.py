"""
Receptor ligero para PC Windows conectado a Pistola Scanner en Render (Nube).
Escucha en tiempo real los códigos escaneados desde tu URL de Render (wss://...)
y los escribe automáticamente donde tengas el cursor (Excel, POS, navegador, etc.).
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import re
import socket
import sys
from urllib.parse import quote, urlparse
from urllib.request import urlopen
import webbrowser
from pathlib import Path
from typing import Any

import aiohttp

from keyboard_wedge import IS_WINDOWS, copy_to_clipboard, type_barcode

IS_FROZEN = bool(getattr(sys, "frozen", False))
BASE_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent
if IS_FROZEN:
    _appdata = os.environ.get("APPDATA") or str(Path.home())
    CONFIG_DIR = Path(_appdata) / "PistolaScanner"
else:
    CONFIG_DIR = BASE_DIR / "certs"
CLOUD_CONFIG_PATH = CONFIG_DIR / "cloud_config.json"
DEFAULT_RENDER_URL = "https://pistolaescaneo.onrender.com"


def normalize_render_url(raw: str) -> str:
    url = (raw or "").strip()
    if not url:
        return ""
    if not url.startswith(("http://", "https://", "ws://", "wss://")):
        url = "https://" + url
    parsed = urlparse(url)
    scheme = parsed.scheme
    if scheme == "ws":
        scheme = "http"
    elif scheme == "wss":
        scheme = "https"
    return f"{scheme}://{parsed.netloc}"


def normalize_room(raw: str | None) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", (raw or "").strip())
    return (cleaned[:24].lower()) or "principal"


def to_ws_url(http_base: str, pin: str, host_name: str, room: str) -> str:
    parsed = urlparse(http_base)
    ws_scheme = "wss" if parsed.scheme == "https" else "ws"
    return (
        f"{ws_scheme}://{parsed.netloc}/ws"
        f"?role=pc_agent&pin={quote(pin)}&room={quote(room)}&host={quote(host_name)}"
    )


def load_or_prompt_config(
    cli_url: str | None,
    cli_pin: str | None,
    cli_room: str | None,
    reconfig: bool,
) -> tuple[str, str, str]:
    saved: dict[str, Any] = {}
    if CLOUD_CONFIG_PATH.exists():
        try:
            saved = json.loads(CLOUD_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            saved = {}

    url = normalize_render_url(cli_url or ("" if reconfig else saved.get("render_url", "")))
    pin = (cli_pin or ("" if reconfig else saved.get("pin", ""))).strip()
    room_raw = cli_room if cli_room is not None else ("" if reconfig else saved.get("room", ""))

    changed = False
    if not url:
        print("=" * 64)
        print("  CONFIGURACIÓN INICIAL — CONECTAR PC A RENDER")
        print("=" * 64)
        while not url:
            raw_u = input(f"  1) URL de Render [Enter = {DEFAULT_RENDER_URL}]: ").strip()
            url = normalize_render_url(raw_u or DEFAULT_RENDER_URL)
        changed = True

    if not pin:
        server_requires_pin = True
        try:
            with urlopen(f"{url}/api/status", timeout=8) as resp:
                st = json.loads(resp.read().decode("utf-8"))
                if st.get("pin_disabled") or not st.get("auth_required"):
                    server_requires_pin = False
        except Exception:
            pass

        if not server_requires_pin:
            pin = "public"
            changed = True
        else:
            raw_p = input("  2) Ingresa tu SCANNER_PIN de Render (o Enter si es acceso libre): ").strip()
            pin = raw_p or "public"
            changed = True

    if not room_raw:
        default_room = normalize_room(socket.gethostname() or "principal")
        raw_r = input(
            f"  3) Estación/Sala (la que ves en la web, ej. sala-7464) [Enter = '{default_room}']: "
        ).strip()
        room = normalize_room(raw_r or default_room)
        changed = True
    else:
        room = normalize_room(room_raw)

    if changed or cli_url or cli_pin or cli_room:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CLOUD_CONFIG_PATH.write_text(
            json.dumps({"render_url": url, "pin": pin, "room": room}, indent=2),
            encoding="utf-8",
        )

    return url, pin, room


async def run_agent(
    render_url: str,
    pin: str,
    room: str,
    open_panel: bool,
    max_seconds: float | None = None,
) -> None:
    if not IS_WINDOWS:
        print("[AVISO] Este receptor está diseñado para escribir teclas en Windows.")

    host_name = socket.gethostname() or "PC-Windows"
    ws_url = to_ws_url(render_url, pin, host_name, room)
    type_lock = asyncio.Lock()
    opened_once = False
    start_ts = asyncio.get_running_loop().time()

    reconfig_cmd = "PistolaReceptor.exe --reconfig" if IS_FROZEN else "Conectar_PC_a_Render.bat --reconfig"
    print("=" * 66)
    print("  RECEPTOR WINDOWS — PISTOLA SCANNER CLOUD (RENDER)")
    print("=" * 66)
    print(f"  Servidor Nube : {render_url}")
    print(f"  Estación/Sala : {room}")
    print(f"  Equipo Local  : {host_name}")
    print(f"  Para cambiar URL, PIN o Sala: {reconfig_cmd}")
    print("=" * 66)

    timeout = aiohttp.ClientTimeout(total=None, sock_connect=45, sock_read=65)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        while True:
            if max_seconds and (asyncio.get_running_loop().time() - start_ts) >= max_seconds:
                return

            try:
                print("Conectando con Render (si estaba en reposo puede tardar ~30s)...", flush=True)
                # Despertar servicio HTTP primero por si estaba dormido en Render Free
                try:
                    async with session.get(f"{render_url}/healthz", timeout=aiohttp.ClientTimeout(total=50)):
                        pass
                except Exception:
                    pass

                async with session.ws_connect(ws_url, heartbeat=25.0) as ws:
                    print(f"🟢 CONECTADO A RENDER (Sala '{room}') — Listo para escribir códigos!", flush=True)
                    if open_panel and not opened_once:
                        opened_once = True
                        webbrowser.open(f"{render_url}/?pin={quote(pin)}&room={quote(room)}")

                    async def _keepalive() -> None:
                        while not ws.closed:
                            await asyncio.sleep(25.0)
                            if not ws.closed:
                                await ws.send_json({"type": "ping"})

                    ka_task = asyncio.create_task(_keepalive())
                    try:
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                data = json.loads(msg.data)
                                mtype = data.get("type")

                                if mtype == "auth_error":
                                    print(f"\n[ERROR] {data.get('message', 'PIN incorrecto')}.")
                                    print("Ejecuta Conectar_PC_a_Render.bat --reconfig para corregir el PIN.")
                                    return

                                if mtype == "type_scan":
                                    scan_id = int(data.get("scan_id", 0))
                                    code = str(data.get("code", ""))
                                    fmt = str(data.get("format", "BARCODE")).upper()
                                    qty = max(1, min(int(data.get("qty", 1)), 99))
                                    settings = data.get("settings") or {}

                                    ok = False
                                    async with type_lock:
                                        try:
                                            if settings.get("enabled", True) and IS_WINDOWS:
                                                for i in range(qty):
                                                    await asyncio.to_thread(
                                                        type_barcode,
                                                        code,
                                                        suffix=settings.get("suffix", "enter"),
                                                        prefix=settings.get("prefix", ""),
                                                        method=settings.get("method", "unicode"),
                                                        copy_also=(
                                                            i == qty - 1
                                                            and bool(settings.get("copy_also", False))
                                                        ),
                                                    )
                                                    if qty > 1 and i < qty - 1:
                                                        await asyncio.sleep(0.035)
                                                ok = True
                                            elif settings.get("copy_also", False) and IS_WINDOWS:
                                                await asyncio.to_thread(copy_to_clipboard, code)
                                        except Exception as exc:
                                            print(f"  [!] Error al escribir teclado: {exc}", flush=True)

                                    await ws.send_json({"type": "agent_ack", "scan_id": scan_id, "ok": ok})
                                    now_t = datetime.datetime.now().strftime("%H:%M:%S")
                                    qty_txt = f" (x{qty})" if qty > 1 else ""
                                    print(f"  ✓ [{now_t}] Escrito: {code}{qty_txt} [{fmt}]", flush=True)

                            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                break
                    finally:
                        ka_task.cancel()

            except asyncio.CancelledError:
                break
            except Exception as exc:
                print(f"Conexión interrumpida ({exc}). Reintentando en 3s...", flush=True)

            if max_seconds and (asyncio.get_running_loop().time() - start_ts) >= max_seconds:
                return
            await asyncio.sleep(3.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Receptor Windows para Pistola Scanner en Render")
    parser.add_argument("--url", type=str, default=None, help="URL de Render (ej. https://tu-app.onrender.com)")
    parser.add_argument("--pin", type=str, default=None, help="SCANNER_PIN configurado en Render")
    parser.add_argument("--room", type=str, default=None, help="Estación/Sala para aislar esta PC (ej. caja1)")
    parser.add_argument("--reconfig", action="store_true", help="Volver a ingresar URL, PIN y Sala")
    parser.add_argument("--no-browser", action="store_true", help="No abrir panel web al conectar")
    args = parser.parse_args()

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    render_url, pin, room = load_or_prompt_config(args.url, args.pin, args.room, args.reconfig)
    try:
        asyncio.run(run_agent(render_url, pin, room, open_panel=not args.no_browser))
    except KeyboardInterrupt:
        print("\nReceptor desconectado.")


if __name__ == "__main__":
    main()
