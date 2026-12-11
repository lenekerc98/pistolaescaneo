"""
Receptor ligero para PC Windows conectado a Pistola Scanner en Render (Nube).
Escucha en tiempo real los códigos escaneados desde tu URL de Render (wss://...)
y los escribe automáticamente donde tengas el cursor (Excel, POS, navegador, etc.).

Funciona como "servicio" local: expone un pequeño API en http://127.0.0.1:47800
para que el panel web de Render detecte que el receptor está activo y pueda
conectarlo / desconectarlo de una sala con un botón.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime
import json
import os
import re
import socket
import sys
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen
import webbrowser
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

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

LOCAL_API_HOST = "127.0.0.1"
LOCAL_API_PORT = 47800
LOCAL_DEV_ORIGINS = {"http://localhost:8080", "http://127.0.0.1:8080"}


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
    """Misma regla que el servidor: 8 dígitos -> 1234-5678."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", (raw or "").strip())
    digits = cleaned.replace("-", "")
    if re.fullmatch(r"\d{8}", digits):
        return f"{digits[:4]}-{digits[4:]}"
    return (cleaned[:24].lower()) or "principal"


def to_ws_url(http_base: str, pin: str, host_name: str, room: str) -> str:
    parsed = urlparse(http_base)
    ws_scheme = "wss" if parsed.scheme == "https" else "ws"
    return (
        f"{ws_scheme}://{parsed.netloc}/ws"
        f"?role=pc_agent&pin={quote(pin)}&room={quote(room)}&host={quote(host_name)}"
    )


def save_config(url: str, pin: str, room: str) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CLOUD_CONFIG_PATH.write_text(
            json.dumps({"render_url": url, "pin": pin, "room": room}, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def load_or_prompt_config(
    cli_url: str | None,
    cli_pin: str | None,
    cli_room: str | None,
    reconfig: bool,
) -> tuple[str, str, str]:
    """Devuelve (url, pin, sala). La sala puede quedar vacía: se elige luego desde el panel web."""
    saved: dict[str, Any] = {}
    if CLOUD_CONFIG_PATH.exists():
        try:
            saved = json.loads(CLOUD_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            saved = {}

    url = normalize_render_url(cli_url or ("" if reconfig else saved.get("render_url", "")))
    pin = (cli_pin or ("" if reconfig else saved.get("pin", ""))).strip()
    room_raw = cli_room if cli_room is not None else ("" if reconfig else saved.get("room", ""))
    # Salas antiguas ("sala-1234", "equipo-1234") ya no se usan: ahora son códigos de 8 dígitos.
    if cli_room is None and re.fullmatch(r"(sala|equipo)-\d{4}", room_raw or ""):
        room_raw = ""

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
        else:
            raw_p = input("  2) Ingresa tu SCANNER_PIN de Render (o Enter si es acceso libre): ").strip()
            pin = raw_p or "public"
        changed = True

    if room_raw:
        room = normalize_room(room_raw)
    elif reconfig:
        raw_r = input(
            "  3) Sala de 8 dígitos (ej. 1234-5678) [Enter = elegirla luego desde el panel web]: "
        ).strip()
        room = normalize_room(raw_r) if raw_r else ""
        changed = True
    else:
        room = ""

    if changed or cli_url or cli_pin or cli_room:
        save_config(url, pin, room)

    return url, pin, room


class AgentController:
    """Mantiene (o no) la conexión WebSocket con Render para una sala concreta."""

    def __init__(self, render_url: str, pin: str, host_name: str) -> None:
        self.render_url = render_url
        self.pin = pin
        self.host_name = host_name
        self.room = ""
        self.status = "idle"  # idle | connecting | connected | error
        self.message = "Sin sala. Conéctalo desde el panel web."
        self.connected_at = ""
        self.last_scan = ""
        self._task: asyncio.Task[None] | None = None
        self._type_lock = asyncio.Lock()
        self._session: aiohttp.ClientSession | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "ok": True,
            "service": "pistola-receptor",
            "host": self.host_name,
            "render_url": self.render_url,
            "room": self.room,
            "status": self.status,
            "connected": self.status == "connected",
            "message": self.message,
            "connected_at": self.connected_at,
            "last_scan": self.last_scan,
        }

    async def start(self) -> None:
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=45, sock_read=65)
        self._session = aiohttp.ClientSession(timeout=timeout)

    async def close(self) -> None:
        await self.disconnect()
        if self._session:
            await self._session.close()

    async def connect(self, room: str, pin: str | None = None) -> None:
        await self.disconnect(message=None)
        self.room = normalize_room(room)
        if pin:
            self.pin = pin
        save_config(self.render_url, self.pin, self.room)
        self.status = "connecting"
        self.message = f"Conectando a sala '{self.room}'..."
        self._task = asyncio.create_task(self._run(self.room))

    async def disconnect(self, message: str | None = "Desconectado manualmente.") -> None:
        task, self._task = self._task, None
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if message is not None:
            self.status = "idle"
            self.message = message
            self.connected_at = ""
            if self.room:
                print(f"⛔ {message} (sala '{self.room}')", flush=True)

    async def _run(self, room: str) -> None:
        assert self._session is not None
        session = self._session
        ws_url = to_ws_url(self.render_url, self.pin, self.host_name, room)

        while True:
            try:
                self.status = "connecting"
                print("Conectando con Render (si estaba en reposo puede tardar ~30s)...", flush=True)
                # Despertar servicio HTTP primero por si estaba dormido en Render Free
                with contextlib.suppress(Exception):
                    async with session.get(
                        f"{self.render_url}/healthz", timeout=aiohttp.ClientTimeout(total=50)
                    ):
                        pass

                async with session.ws_connect(ws_url, heartbeat=25.0) as ws:
                    self.status = "connected"
                    self.connected_at = datetime.datetime.now().strftime("%H:%M:%S")
                    self.message = f"Conectado a sala '{room}'. Escribiendo en el cursor (Excel)."
                    print(f"🟢 CONECTADO A RENDER (Sala '{room}') — Listo para escribir códigos!", flush=True)

                    async def _keepalive() -> None:
                        while not ws.closed:
                            await asyncio.sleep(25.0)
                            if not ws.closed:
                                await ws.send_json({"type": "ping"})

                    ka_task = asyncio.create_task(_keepalive())
                    try:
                        async for msg in ws:
                            if msg.type != aiohttp.WSMsgType.TEXT:
                                if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                    break
                                continue
                            data = json.loads(msg.data)
                            mtype = data.get("type")

                            if mtype == "auth_error":
                                self.status = "error"
                                self.message = data.get("message", "PIN incorrecto")
                                print(f"\n[ERROR] {self.message}. Ejecuta con --reconfig para corregir el PIN.")
                                return

                            if mtype == "agent_disconnect":
                                self.status = "idle"
                                self.connected_at = ""
                                self.message = "Desconectado desde el panel de Render."
                                print("⛔ Desconectado desde el panel de Render. Esperando nueva orden...", flush=True)
                                return

                            if mtype == "type_scan":
                                await self._handle_scan(ws, data)
                    finally:
                        ka_task.cancel()

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.status = "connecting"
                self.message = f"Reconectando ({exc})..."
                print(f"Conexión interrumpida ({exc}). Reintentando en 3s...", flush=True)

            await asyncio.sleep(3.0)

    async def _handle_scan(self, ws: aiohttp.ClientWebSocketResponse, data: dict[str, Any]) -> None:
        scan_id = int(data.get("scan_id", 0))
        code = str(data.get("code", ""))
        fmt = str(data.get("format", "BARCODE")).upper()
        qty = max(1, min(int(data.get("qty", 1)), 99))
        settings = data.get("settings") or {}

        ok = False
        async with self._type_lock:
            try:
                if settings.get("enabled", True) and IS_WINDOWS:
                    for i in range(qty):
                        await asyncio.to_thread(
                            type_barcode,
                            code,
                            suffix=settings.get("suffix", "enter"),
                            prefix=settings.get("prefix", ""),
                            method=settings.get("method", "unicode"),
                            copy_also=(i == qty - 1 and bool(settings.get("copy_also", False))),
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
        self.last_scan = f"{now_t} · {code}"
        qty_txt = f" (x{qty})" if qty > 1 else ""
        print(f"  ✓ [{now_t}] Escrito: {code}{qty_txt} [{fmt}]", flush=True)


# --- API local (127.0.0.1) para que el panel web de Render controle el receptor ---


def _allowed_origins(render_url: str) -> set[str]:
    return {render_url.rstrip("/")} | LOCAL_DEV_ORIGINS


def _cors_headers(request: web.Request, allowed: set[str]) -> dict[str, str]:
    origin = request.headers.get("Origin", "")
    if origin not in allowed:
        return {}
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Allow-Private-Network": "true",
        "Vary": "Origin",
    }


def create_local_api(ctrl: AgentController) -> web.Application:
    allowed = _allowed_origins(ctrl.render_url)

    @web.middleware
    async def guard(request: web.Request, handler: Any) -> web.StreamResponse:
        origin = request.headers.get("Origin", "")
        # Solo el panel de TU Render (o el panel local) puede controlar el receptor.
        if origin and origin not in allowed:
            return web.json_response({"ok": False, "error": "Origen no permitido"}, status=403)
        if request.method == "POST" and not origin:
            return web.json_response({"ok": False, "error": "Origen requerido"}, status=403)
        if request.method == "OPTIONS":
            return web.Response(status=204, headers=_cors_headers(request, allowed))
        resp = await handler(request)
        resp.headers.update(_cors_headers(request, allowed))
        return resp

    async def h_status(request: web.Request) -> web.Response:
        return web.json_response(ctrl.snapshot())

    async def h_connect(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            body = {}
        room = str(body.get("room", "")).strip()
        if not room:
            return web.json_response({"ok": False, "error": "Falta la sala"}, status=400)
        pin = str(body.get("pin", "")).strip() or None
        await ctrl.connect(room, pin)
        return web.json_response(ctrl.snapshot())

    async def h_disconnect(request: web.Request) -> web.Response:
        await ctrl.disconnect(message="Desconectado desde el panel web.")
        return web.json_response(ctrl.snapshot())

    async def h_options(request: web.Request) -> web.Response:
        return web.Response(status=204)

    app = web.Application(middlewares=[guard])
    app.router.add_get("/status", h_status)
    app.router.add_post("/connect", h_connect)
    app.router.add_post("/disconnect", h_disconnect)
    app.router.add_route("OPTIONS", "/{tail:.*}", h_options)
    return app


def forward_to_running_service(room: str, render_url: str) -> bool:
    """Si ya hay un receptor corriendo, le pide que cambie de sala y termina."""
    try:
        body = json.dumps({"room": room}).encode("utf-8")
        req = Request(
            f"http://{LOCAL_API_HOST}:{LOCAL_API_PORT}/connect",
            data=body,
            headers={"Content-Type": "application/json", "Origin": render_url.rstrip("/")},
            method="POST",
        )
        with urlopen(req, timeout=4) as resp:
            return resp.status == 200
    except Exception:
        return False


async def run_service(render_url: str, pin: str, room: str, open_panel: bool) -> None:
    if not IS_WINDOWS:
        print("[AVISO] Este receptor está diseñado para escribir teclas en Windows.")

    host_name = socket.gethostname() or "PC-Windows"
    ctrl = AgentController(render_url, pin, host_name)
    await ctrl.start()

    runner = web.AppRunner(create_local_api(ctrl), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=LOCAL_API_HOST, port=LOCAL_API_PORT)
    try:
        await site.start()
    except OSError:
        await runner.cleanup()
        await ctrl.close()
        if room and forward_to_running_service(room, render_url):
            print(f"El receptor ya estaba abierto: se cambió a la sala '{room}'.")
        else:
            print(f"El receptor ya está en ejecución (puerto {LOCAL_API_PORT}). Contrólalo desde el panel web.")
        return

    reconfig_cmd = "PistolaReceptor.exe --reconfig" if IS_FROZEN else "Conectar_PC_a_Render.bat --reconfig"
    print("=" * 66)
    print("  RECEPTOR WINDOWS — PISTOLA SCANNER CLOUD (RENDER)")
    print("=" * 66)
    print(f"  Servidor Nube : {render_url}")
    print(f"  Equipo Local  : {host_name}")
    print(f"  Servicio local: http://{LOCAL_API_HOST}:{LOCAL_API_PORT} (lo detecta el panel web)")
    print(f"  Para cambiar URL o PIN: {reconfig_cmd}")
    print("=" * 66)

    if room:
        await ctrl.connect(room)
    else:
        print("Esperando a que pulses 'Conectar a Excel' en el panel web de Render...", flush=True)

    if open_panel:
        panel = f"{render_url}/?room={quote(room)}" if room else f"{render_url}/"
        webbrowser.open(panel)

    try:
        await asyncio.Event().wait()
    finally:
        await ctrl.close()
        await runner.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description="Receptor Windows para Pistola Scanner en Render")
    parser.add_argument("--url", type=str, default=None, help="URL de Render (ej. https://tu-app.onrender.com)")
    parser.add_argument("--pin", type=str, default=None, help="SCANNER_PIN configurado en Render")
    parser.add_argument("--room", type=str, default=None, help="Sala de 8 dígitos (ej. 1234-5678)")
    parser.add_argument("--reconfig", action="store_true", help="Volver a ingresar URL, PIN y Sala")
    parser.add_argument("--idle", action="store_true", help="Iniciar sin conectarse; esperar al panel web")
    parser.add_argument("--no-browser", action="store_true", help="No abrir panel web al iniciar")
    args = parser.parse_args()

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    render_url, pin, room = load_or_prompt_config(args.url, args.pin, args.room, args.reconfig)
    if args.idle:
        room = ""
    try:
        asyncio.run(run_service(render_url, pin, room, open_panel=not args.no_browser))
    except KeyboardInterrupt:
        print("\nReceptor desconectado.")


if __name__ == "__main__":
    main()
