"""
Servidor principal de Pistola Scanner (Modo Híbrido: Local Wi-Fi + Nube Render).
- Modo Local (Windows):
    Panel en PC: http://localhost:8080
    Móvil HTTPS: https://<IP-WIFI>:8443/scanner
    Escribe directo en Windows usando Win32 SendInput.
- Modo Nube (Render / Linux):
    Detecta automáticamente la variable de entorno PORT / RENDER.
    Sirve la PWA móvil con HTTPS real de Render y retransmite cada escaneo en
    tiempo real por WebSocket hacia `receptor_pc.py` ejecutándose en tu Windows.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import datetime
import io
import json
import os
import re
import secrets
import ssl
import struct
import subprocess
import sys
import webbrowser
import zlib
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web
import segno

from certs_manager import ensure_tls_certificates, get_local_ips
from keyboard_wedge import IS_WINDOWS, copy_to_clipboard, type_barcode

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
CERTS_DIR = BASE_DIR / "certs"
SETTINGS_PATH = CERTS_DIR / "settings.json"
PIN_PATH = CERTS_DIR / "pairing_pin.txt"

FIREWALL_RULE_NAME = "Pistola Scanner Wi-Fi"


def _make_scanner_png(size: int) -> bytes:
    """Genera un ícono PNG nítido en memoria (sin dependencias externas) para instalar la PWA."""
    bg = (15, 23, 42, 255)
    card = (30, 41, 59, 255)
    bar = (248, 250, 252, 255)
    laser = (16, 185, 129, 255)
    glow = (16, 185, 129, 95)

    bar_pattern = [1, 1, 0, 1, 0, 0, 1, 1, 1, 0, 1, 0, 1, 1, 0, 0, 1, 0, 1, 1, 0, 1, 0, 1, 1]
    n_slots = len(bar_pattern)

    margin = int(size * 0.10)
    bar_left = int(size * 0.20)
    bar_right = int(size * 0.80)
    bar_top = int(size * 0.24)
    bar_bottom = int(size * 0.76)
    laser_y = size // 2
    laser_half = max(2, int(size * 0.022))
    glow_half = max(5, int(size * 0.06))

    rows = bytearray()
    bar_width_px = max(1, bar_right - bar_left)

    for y in range(size):
        rows.append(0)
        in_card_y = margin <= y < (size - margin)
        in_bar_y = bar_top <= y < bar_bottom
        dist_laser = abs(y - laser_y)

        for x in range(size):
            in_card = in_card_y and (margin <= x < (size - margin))
            px = card if in_card else bg

            if in_bar_y and (bar_left <= x < bar_right):
                slot = min(n_slots - 1, ((x - bar_left) * n_slots) // bar_width_px)
                if bar_pattern[slot] == 1:
                    px = bar

            if (margin // 2) <= x < (size - margin // 2):
                if dist_laser <= laser_half:
                    px = laser
                elif dist_laser <= glow_half and px != laser:
                    alpha = glow[3] * (glow_half - dist_laser) // glow_half
                    inv = 255 - alpha
                    px = (
                        (px[0] * inv + glow[0] * alpha) // 255,
                        (px[1] * inv + glow[1] * alpha) // 255,
                        (px[2] * inv + glow[2] * alpha) // 255,
                        255,
                    )

            rows.extend(px)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    compressed = zlib.compress(bytes(rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", compressed)
        + _chunk(b"IEND", b"")
    )


ICON_192_BYTES = _make_scanner_png(192)
ICON_512_BYTES = _make_scanner_png(512)


def _is_localhost(request: web.Request) -> bool:
    if request.headers.get("X-Forwarded-For"):
        return False
    remote = (request.remote or "").strip()
    return remote in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost")


def _extract_pin(request: web.Request) -> str:
    return (
        request.headers.get("X-Scanner-Pin", "").strip()
        or request.query.get("pin", "").strip()
    )


def _normalize_room(raw: str | None) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", (raw or "").strip())
    digits = cleaned.replace("-", "")
    if re.fullmatch(r"\d{8}", digits):
        return f"{digits[:4]}-{digits[4:]}"
    return (cleaned[:24].lower()) or "principal"


def _is_authorized_admin(request: web.Request) -> bool:
    state: ScannerAppState = request.app["state"]
    if not state.cloud_mode and _is_localhost(request):
        return True
    if state.pin_disabled:
        return True
    pin = _extract_pin(request)
    return bool(pin) and secrets.compare_digest(pin, state.pin)


def _load_or_create_pin(cloud_mode: bool = False) -> tuple[str, bool]:
    """Retorna (pin, viene_de_env). En Render sin SCANNER_PIN configurado, permite acceso abierto por Salas."""
    env_pin = os.environ.get("SCANNER_PIN", "").strip()
    if env_pin:
        return env_pin, True
    if cloud_mode:
        return "public", False

    CERTS_DIR.mkdir(parents=True, exist_ok=True)
    if PIN_PATH.exists():
        pin = PIN_PATH.read_text(encoding="utf-8").strip()
        if len(pin) >= 4:
            return pin, False
    return _regenerate_pin(), False


def _regenerate_pin() -> str:
    CERTS_DIR.mkdir(parents=True, exist_ok=True)
    pin = f"{secrets.randbelow(900000) + 100000}"
    PIN_PATH.write_text(pin, encoding="utf-8")
    return pin


DEFAULT_SETTINGS: dict[str, Any] = {
    "enabled": True,
    "suffix": "enter",
    "prefix": "",
    "method": "unicode",
    "copy_also": False,
}


def _load_settings() -> dict[str, Any]:
    data = dict(DEFAULT_SETTINGS)
    if SETTINGS_PATH.exists():
        try:
            loaded = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                for k in DEFAULT_SETTINGS:
                    if k in loaded:
                        data[k] = loaded[k]
        except Exception:
            pass
    return data


def _save_settings(settings: dict[str, Any]) -> None:
    try:
        CERTS_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS_PATH.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    except Exception:
        pass


def check_firewall_status() -> dict[str, Any]:
    if not IS_WINDOWS:
        return {"rule_exists": True, "rule_name": FIREWALL_RULE_NAME, "network_category": "Cloud"}

    rule_exists = False
    network_category = "Desconocida"
    try:
        res = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", f"name={FIREWALL_RULE_NAME}"],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        rule_exists = res.returncode == 0
    except Exception:
        pass

    try:
        ps = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-NetConnectionProfile | Select-Object -First 1).NetworkCategory.ToString()",
            ],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if ps.returncode == 0 and ps.stdout.strip():
            network_category = ps.stdout.strip()
    except Exception:
        pass

    return {
        "rule_exists": rule_exists,
        "rule_name": FIREWALL_RULE_NAME,
        "network_category": network_category,
    }


def authorize_firewall_ports(http_port: int, https_port: int) -> bool:
    if not IS_WINDOWS:
        return True
    ports = f"{http_port},{https_port}"
    ps_cmd = (
        f"$cmd = 'advfirewall firewall delete rule name=\"{FIREWALL_RULE_NAME}\" & "
        f"netsh advfirewall firewall add rule name=\"{FIREWALL_RULE_NAME}\" "
        f"dir=in action=allow protocol=TCP localport={ports} profile=any'; "
        f"Start-Process -FilePath 'cmd.exe' -ArgumentList '/c', (\"netsh \" + $cmd) -Verb RunAs -WindowStyle Hidden -Wait"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if res.returncode != 0:
        return False
    return check_firewall_status()["rule_exists"]


class RoomState:
    def __init__(self, room_id: str, default_settings: dict[str, Any]) -> None:
        self.room_id = room_id
        self.settings = dict(default_settings)
        self.history: list[dict[str, Any]] = []
        self.pc_sockets: set[web.WebSocketResponse] = set()
        self.phone_sockets: dict[web.WebSocketResponse, dict[str, Any]] = {}
        self.agent_sockets: dict[web.WebSocketResponse, dict[str, Any]] = {}
        self.scan_counter = 0

    def phones_list(self) -> list[dict[str, Any]]:
        return list(self.phone_sockets.values())

    def agents_list(self) -> list[dict[str, Any]]:
        return list(self.agent_sockets.values())


class ScannerAppState:
    def __init__(
        self,
        http_port: int,
        https_port: int,
        local_ips: list[str],
        ca_crt: Path | None,
        cloud_mode: bool = False,
    ) -> None:
        self.cloud_mode = cloud_mode
        self.http_port = http_port
        self.https_port = https_port
        self.local_ips = local_ips or ["127.0.0.1"]
        self.selected_ip = self.local_ips[0]
        self.ca_crt_path = ca_crt
        self.pin, self.pin_from_env = _load_or_create_pin(cloud_mode=cloud_mode)
        self.pin_disabled = self.pin.lower() in ("off", "public", "none")
        self.base_settings = _load_settings()
        self.rooms: dict[str, RoomState] = {}
        self.pending_agent_acks: dict[int, tuple[asyncio.Future[bool], int]] = {}
        self.global_scan_seq = 0
        self.type_lock = asyncio.Lock()
        self.firewall = check_firewall_status() if not cloud_mode else {
            "rule_exists": True,
            "rule_name": "Nube HTTPS",
            "network_category": "Cloud",
        }

    def get_room(self, room_id: str | None = None) -> RoomState:
        rid = _normalize_room(room_id)
        room = self.rooms.get(rid)
        if room is None:
            room = RoomState(rid, self.base_settings)
            self.rooms[rid] = room
        return room

    def public_base_url(self, request: web.Request | None = None) -> str:
        env_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        if request is not None and self.cloud_mode:
            proto = request.headers.get("X-Forwarded-Proto", request.scheme or "https").split(",")[0].strip()
            host = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or ""
            if host:
                return f"{proto}://{host}"
        if env_url:
            return env_url
        host_ip = self.selected_ip
        return f"https://{host_ip}:{self.https_port}"

    def scanner_url(
        self,
        ip: str | None = None,
        include_pin: bool = True,
        request: web.Request | None = None,
        room_id: str = "principal",
    ) -> str:
        rid = _normalize_room(room_id)
        if self.cloud_mode:
            base = f"{self.public_base_url(request)}/scanner"
        else:
            host = ip or self.selected_ip
            base = f"https://{host}:{self.https_port}/scanner"
        params: list[str] = []
        if include_pin and not self.pin_disabled:
            params.append(f"pin={self.pin}")
        if rid != "principal":
            params.append(f"room={rid}")
        return f"{base}?{'&'.join(params)}" if params else base

    def qr_svg(
        self,
        ip: str | None = None,
        request: web.Request | None = None,
        room_id: str = "principal",
    ) -> str:
        url = self.scanner_url(ip=ip, include_pin=True, request=request, room_id=room_id)
        qr = segno.make(url, error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="svg", scale=6, border=2, dark="#0f172a", light="#ffffff", xmldecl=False)
        return buf.getvalue().decode("utf-8")

    async def broadcast_pcs(self, room: RoomState, payload: dict[str, Any]) -> None:
        dead: list[web.WebSocketResponse] = []
        msg = json.dumps(payload, ensure_ascii=False)
        for ws in list(room.pc_sockets):
            try:
                await ws.send_str(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            room.pc_sockets.discard(ws)

    async def broadcast_phones(self, room: RoomState, payload: dict[str, Any]) -> None:
        dead: list[web.WebSocketResponse] = []
        msg = json.dumps(payload, ensure_ascii=False)
        for ws in list(room.phone_sockets.keys()):
            try:
                await ws.send_str(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            room.phone_sockets.pop(ws, None)

    async def broadcast_agents(self, room: RoomState, payload: dict[str, Any]) -> int:
        dead: list[web.WebSocketResponse] = []
        msg = json.dumps(payload, ensure_ascii=False)
        sent_count = 0
        for ws in list(room.agent_sockets.keys()):
            try:
                await ws.send_str(msg)
                sent_count += 1
            except Exception:
                dead.append(ws)
        for ws in dead:
            room.agent_sockets.pop(ws, None)
        if dead:
            await self.broadcast_pcs(room, {"type": "agents", "agents": room.agents_list()})
        return sent_count

    async def process_scan(
        self,
        code: str,
        fmt: str = "unknown",
        device_name: str = "Teléfono",
        qty: int = 1,
        room_id: str = "principal",
    ) -> dict[str, Any]:
        room = self.get_room(room_id)
        code_clean = (code or "").strip("\r\n")
        if not code_clean:
            return {"ok": False, "error": "Código vacío"}

        qty = max(1, min(int(qty or 1), 99))
        typed = False
        error_msg = None
        room.scan_counter += 1
        self.global_scan_seq += 1
        scan_id = self.global_scan_seq

        if room.settings.get("enabled", True):
            if not self.cloud_mode and IS_WINDOWS and not room.agent_sockets:
                # Modo Local Windows: escribe directo en el teclado
                async with self.type_lock:
                    try:
                        for i in range(qty):
                            await asyncio.to_thread(
                                type_barcode,
                                code_clean,
                                suffix=room.settings.get("suffix", "enter"),
                                prefix=room.settings.get("prefix", ""),
                                method=room.settings.get("method", "unicode"),
                                copy_also=(
                                    i == qty - 1 and bool(room.settings.get("copy_also", False))
                                ),
                            )
                            if qty > 1 and i < qty - 1:
                                await asyncio.sleep(0.035)
                        typed = True
                    except Exception as exc:
                        error_msg = str(exc)
            else:
                # Modo Nube (Render) o con receptor conectado en la sala: retransmitir a los receptores de esa sala
                if room.agent_sockets:
                    loop = asyncio.get_running_loop()
                    fut: asyncio.Future[bool] = loop.create_future()
                    sent = await self.broadcast_agents(
                        room,
                        {
                            "type": "type_scan",
                            "scan_id": scan_id,
                            "code": code_clean,
                            "format": fmt,
                            "qty": qty,
                            "settings": room.settings,
                        },
                    )
                    if sent > 0:
                        self.pending_agent_acks[scan_id] = (fut, sent)
                        try:
                            typed = await asyncio.wait_for(fut, timeout=3.5)
                        except asyncio.TimeoutError:
                            error_msg = "Sin respuesta del receptor PC"
                        finally:
                            self.pending_agent_acks.pop(scan_id, None)
                    else:
                        error_msg = "Receptor PC desconectado"
                else:
                    error_msg = f"Sin PC conectada en sala '{room.room_id}'"
        else:
            if not self.cloud_mode and IS_WINDOWS and room.settings.get("copy_also", False):
                await asyncio.to_thread(copy_to_clipboard, code_clean)

        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry = {
            "id": room.scan_counter,
            "timestamp": now_str,
            "time_short": now_str.split(" ")[1],
            "code": code_clean,
            "format": (fmt or "barcode").upper(),
            "qty": qty,
            "device": device_name,
            "room": room.room_id,
            "typed": typed,
            "error": error_msg,
        }
        room.history.insert(0, entry)
        if len(room.history) > 1000:
            room.history = room.history[:1000]

        await self.broadcast_pcs(room, {"type": "new_scan", "entry": entry})
        return {"ok": True, "entry": entry}


# --- Handlers HTTP & WebSocket ---


async def handle_healthz(request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def handle_index(request: web.Request) -> web.StreamResponse:
    state: ScannerAppState = request.app["state"]
    ua = request.headers.get("User-Agent", "").lower()
    is_mobile = any(tok in ua for tok in ("android", "iphone", "ipad", "mobile"))

    if state.cloud_mode:
        # En Render, redirigir móviles directo a /scanner y escritorios al Panel PC
        if is_mobile:
            qs = f"?{request.query_string}" if request.query_string else ""
            raise web.HTTPFound(f"/scanner{qs}")
        return web.FileResponse(STATIC_DIR / "pc.html", headers={"Cache-Control": "no-cache"})

    if request.secure or is_mobile or "pin" in request.query:
        qs = f"?{request.query_string}" if request.query_string else ""
        raise web.HTTPFound(f"/scanner{qs}")
    return web.FileResponse(STATIC_DIR / "pc.html", headers={"Cache-Control": "no-cache"})


async def handle_scanner_page(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(STATIC_DIR / "scanner.html", headers={"Cache-Control": "no-cache"})


async def handle_ca_cert(request: web.Request) -> web.StreamResponse:
    state: ScannerAppState = request.app["state"]
    if not state.ca_crt_path or not state.ca_crt_path.exists():
        raise web.HTTPNotFound(text="En Modo Nube (Render) no se requiere certificado local.")
    return web.FileResponse(
        state.ca_crt_path,
        headers={
            "Content-Type": "application/x-x509-ca-cert",
            "Content-Disposition": 'attachment; filename="PistolaScanner-CA.crt"',
        },
    )


async def handle_manifest(request: web.Request) -> web.Response:
    state: ScannerAppState = request.app["state"]
    pin_q = request.query.get("pin", "")
    room_q = _normalize_room(request.query.get("room"))
    params: list[str] = []
    if not state.pin_disabled and pin_q and secrets.compare_digest(pin_q, state.pin):
        params.append(f"pin={pin_q}")
    if room_q != "principal":
        params.append(f"room={room_q}")
    start_url = f"/scanner?{'&'.join(params)}" if params else "/scanner"
    manifest = {
        "name": "Pistola Scanner",
        "short_name": "Pistola Scan",
        "description": "Pistola lectora de códigos de barras y QR conectada a tu PC",
        "start_url": start_url,
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#090d16",
        "theme_color": "#090d16",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    return web.json_response(manifest)


async def handle_sw(request: web.Request) -> web.Response:
    sw_js = """
self.addEventListener('install', (e) => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', (e) => { return; });
""".strip()
    return web.Response(text=sw_js, content_type="application/javascript")


async def handle_icon_192(request: web.Request) -> web.Response:
    return web.Response(body=ICON_192_BYTES, content_type="image/png")


async def handle_icon_512(request: web.Request) -> web.Response:
    return web.Response(body=ICON_512_BYTES, content_type="image/png")


async def handle_status(request: web.Request) -> web.Response:
    state: ScannerAppState = request.app["state"]
    room = state.get_room(request.query.get("room"))

    if not state.cloud_mode:
        latest_ips = get_local_ips()
        if latest_ips:
            state.local_ips = latest_ips
            if state.selected_ip not in latest_ips:
                state.selected_ip = latest_ips[0]

        ip_override = request.query.get("ip")
        if ip_override and ip_override in state.local_ips and _is_localhost(request):
            state.selected_ip = ip_override

    if _is_authorized_admin(request):
        active_rooms = sorted(
            {
                "principal",
                room.room_id,
                *(
                    r_id
                    for r_id, r in state.rooms.items()
                    if r.pc_sockets or r.phone_sockets or r.agent_sockets or r.history
                ),
            }
        )
        return web.json_response(
            {
                "cloud_mode": state.cloud_mode,
                "auth_required": False,
                "pin_disabled": state.pin_disabled,
                "pin_from_env": state.pin_from_env,
                "public_base_url": state.public_base_url(request),
                "local_ips": state.local_ips,
                "selected_ip": state.selected_ip,
                "http_port": state.http_port,
                "https_port": state.https_port,
                "pin": "PÚBLICO" if state.pin_disabled else state.pin,
                "room": room.room_id,
                "rooms": active_rooms,
                "scanner_url": state.scanner_url(include_pin=True, request=request, room_id=room.room_id),
                "scanner_url_clean": state.scanner_url(include_pin=False, request=request, room_id=room.room_id),
                "qr_svg": state.qr_svg(request=request, room_id=room.room_id),
                "settings": room.settings,
                "phones": room.phones_list(),
                "agents": room.agents_list(),
                "history": room.history[:100],
                "firewall": state.firewall,
            }
        )

    return web.json_response(
        {
            "cloud_mode": state.cloud_mode,
            "auth_required": True,
            "pin_disabled": state.pin_disabled,
            "room": room.room_id,
            "pc_enabled": room.settings.get("enabled", True),
        }
    )


async def handle_update_settings(request: web.Request) -> web.Response:
    if not _is_authorized_admin(request):
        raise web.HTTPForbidden(text="No autorizado")
    state: ScannerAppState = request.app["state"]
    body = await request.json()
    room = state.get_room(body.get("room") or request.query.get("room"))

    if "enabled" in body:
        room.settings["enabled"] = bool(body["enabled"])
    if "suffix" in body and body["suffix"] in ("enter", "tab", "space", "none"):
        room.settings["suffix"] = body["suffix"]
    if "prefix" in body:
        room.settings["prefix"] = str(body["prefix"])[:32]
    if "method" in body and body["method"] in ("unicode", "clipboard"):
        room.settings["method"] = body["method"]
    if "copy_also" in body:
        room.settings["copy_also"] = bool(body["copy_also"])

    if room.room_id == "principal":
        state.base_settings = dict(room.settings)
        _save_settings(room.settings)
    await state.broadcast_pcs(room, {"type": "settings", "settings": room.settings})
    await state.broadcast_phones(room, {"type": "settings", "settings": room.settings})
    await state.broadcast_agents(room, {"type": "settings", "settings": room.settings})
    return web.json_response({"ok": True, "settings": room.settings})


async def handle_test_type(request: web.Request) -> web.Response:
    if not _is_authorized_admin(request):
        raise web.HTTPForbidden(text="No autorizado")
    state: ScannerAppState = request.app["state"]
    body = await request.json() if request.can_read_body else {}
    room_id = _normalize_room(body.get("room") or request.query.get("room"))
    delay = float(body.get("delay", 2.5))
    sample = str(body.get("code", "7501055300075"))

    async def _delayed_type() -> None:
        await asyncio.sleep(max(0.0, min(delay, 10.0)))
        await state.process_scan(code=sample, fmt="TEST-EAN13", device_name="Prueba Panel", room_id=room_id)

    asyncio.create_task(_delayed_type())
    return web.json_response({"ok": True, "scheduled_in": delay})


async def handle_firewall_check(request: web.Request) -> web.Response:
    if not _is_localhost(request):
        raise web.HTTPForbidden()
    state: ScannerAppState = request.app["state"]
    state.firewall = await asyncio.to_thread(check_firewall_status)
    return web.json_response({"ok": True, "firewall": state.firewall})


async def handle_firewall_authorize(request: web.Request) -> web.Response:
    if not _is_localhost(request):
        raise web.HTTPForbidden(text="Solo permitido en Modo Local desde la PC")
    state: ScannerAppState = request.app["state"]
    authorized = await asyncio.to_thread(
        authorize_firewall_ports, state.http_port, state.https_port
    )
    state.firewall = await asyncio.to_thread(check_firewall_status)
    for r in state.rooms.values():
        await state.broadcast_pcs(r, {"type": "firewall", "firewall": state.firewall})
    return web.json_response({"ok": authorized, "firewall": state.firewall})


async def handle_regenerate_pin(request: web.Request) -> web.Response:
    if not _is_authorized_admin(request):
        raise web.HTTPForbidden(text="No autorizado")
    state: ScannerAppState = request.app["state"]
    room_id = _normalize_room(request.query.get("room"))
    if state.pin_from_env:
        return web.json_response(
            {
                "ok": False,
                "error": "El PIN está fijado por la variable SCANNER_PIN en Render. Cámbialo desde el panel de Render.",
            },
            status=400,
        )

    state.pin = _regenerate_pin()
    for r in state.rooms.values():
        for ws in list(r.phone_sockets.keys()):
            try:
                await ws.send_json({"type": "auth_error", "message": "PIN renovado"})
                await ws.close()
            except Exception:
                pass
        r.phone_sockets.clear()
        await state.broadcast_pcs(r, {"type": "phones", "phones": []})

    return web.json_response(
        {
            "ok": True,
            "pin": state.pin,
            "scanner_url": state.scanner_url(include_pin=True, request=request, room_id=room_id),
            "qr_svg": state.qr_svg(request=request, room_id=room_id),
        }
    )


async def handle_clear_history(request: web.Request) -> web.Response:
    if not _is_authorized_admin(request):
        raise web.HTTPForbidden()
    state: ScannerAppState = request.app["state"]
    room = state.get_room(request.query.get("room"))
    room.history.clear()
    await state.broadcast_pcs(room, {"type": "history_cleared"})
    return web.json_response({"ok": True})


async def handle_export_csv(request: web.Request) -> web.Response:
    if not _is_authorized_admin(request):
        raise web.HTTPForbidden()
    state: ScannerAppState = request.app["state"]
    room = state.get_room(request.query.get("room"))
    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output)
    writer.writerow(["ID", "Fecha_Hora", "Sala", "Codigo", "Cantidad", "Formato", "Dispositivo", "Escrito_en_PC"])
    for item in reversed(room.history):
        writer.writerow(
            [
                item["id"],
                item["timestamp"],
                item.get("room", room.room_id),
                item["code"],
                item.get("qty", 1),
                item["format"],
                item["device"],
                "SI" if item["typed"] else "NO",
            ]
        )
    filename = f"escaneos_{room.room_id}_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return web.Response(
        text=output.getvalue(),
        content_type="text/csv",
        charset="utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


async def handle_http_scan(request: web.Request) -> web.Response:
    state: ScannerAppState = request.app["state"]
    body = await request.json()
    pin = str(body.get("pin", "")).strip()
    room_id = _normalize_room(body.get("room") or request.query.get("room"))
    if not (state.pin_disabled or (_is_localhost(request) and not state.cloud_mode)):
        if not pin or not secrets.compare_digest(pin, state.pin):
            return web.json_response({"ok": False, "error": "PIN inválido"}, status=401)

    res = await state.process_scan(
        code=str(body.get("code", "")),
        fmt=str(body.get("format", "barcode")),
        device_name=str(body.get("device", "Teléfono")),
        qty=int(body.get("qty", 1)),
        room_id=room_id,
    )
    return web.json_response(res)


async def handle_disconnect_phone(request: web.Request) -> web.Response:
    if not _is_authorized_admin(request):
        raise web.HTTPForbidden(text="No autorizado")
    state: ScannerAppState = request.app["state"]
    body = await request.json() if request.can_read_body else {}
    room = state.get_room(body.get("room") or request.query.get("room"))
    target_id = str(body.get("id", "")).strip()
    closed = 0
    for ws, info in list(room.phone_sockets.items()):
        if not target_id or info.get("id") == target_id:
            try:
                await ws.send_json({"type": "kicked", "message": "Desconectado desde el panel de Render"})
                await ws.close(code=4002, message=b"Disconnected by admin")
            except Exception:
                pass
            room.phone_sockets.pop(ws, None)
            closed += 1
    await state.broadcast_pcs(room, {"type": "phones", "phones": room.phones_list()})
    return web.json_response({"ok": True, "disconnected": closed})


async def handle_disconnect_agent(request: web.Request) -> web.Response:
    if not _is_authorized_admin(request):
        raise web.HTTPForbidden(text="No autorizado")
    state: ScannerAppState = request.app["state"]
    body = await request.json() if request.can_read_body else {}
    room = state.get_room(body.get("room") or request.query.get("room"))
    target_id = str(body.get("id", "")).strip()
    closed = 0
    for ws, info in list(room.agent_sockets.items()):
        if not target_id or info.get("id") == target_id:
            try:
                await ws.send_json({"type": "agent_disconnect", "message": "Desconectado desde el panel de Render"})
                await ws.close(code=4002, message=b"Disconnected by admin")
            except Exception:
                pass
            room.agent_sockets.pop(ws, None)
            closed += 1
    await state.broadcast_pcs(room, {"type": "agents", "agents": room.agents_list()})
    return web.json_response({"ok": True, "disconnected": closed})


def _client_ip(request: web.Request) -> str:
    fwd = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    return fwd or request.remote or "Red"


def _friendly_device_name(ua: str, remote_ip: str) -> str:
    ua_l = ua.lower()
    if "iphone" in ua_l:
        model = "iPhone"
    elif "ipad" in ua_l:
        model = "iPad"
    elif "samsung" in ua_l or "sm-" in ua_l:
        model = "Samsung Android"
    elif "pixel" in ua_l:
        model = "Google Pixel"
    elif "xiaomi" in ua_l or "redmi" in ua_l or "poco" in ua_l:
        model = "Xiaomi / Redmi"
    elif "motorola" in ua_l or "moto" in ua_l:
        model = "Motorola"
    elif "android" in ua_l:
        model = "Teléfono Android"
    else:
        model = "Dispositivo Móvil"
    return f"{model} ({remote_ip})"


async def handle_ws(request: web.Request) -> web.WebSocketResponse:
    state: ScannerAppState = request.app["state"]
    role = request.query.get("role", "phone")
    pin = _extract_pin(request)
    room = state.get_room(request.query.get("room"))
    ws = web.WebSocketResponse(heartbeat=20.0)
    await ws.prepare(request)

    # 1. Rol: Panel Web de Control (PC Dashboard)
    if role == "pc":
        if not _is_authorized_admin(request):
            await ws.send_json({"type": "auth_error", "message": "PIN requerido"})
            await ws.close(code=4003, message=b"Unauthorized")
            return ws
        room.pc_sockets.add(ws)
        try:
            await ws.send_json(
                {
                    "type": "init",
                    "room": room.room_id,
                    "settings": room.settings,
                    "phones": room.phones_list(),
                    "agents": room.agents_list(),
                    "history": room.history[:100],
                    "firewall": state.firewall,
                }
            )
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    pass
        finally:
            room.pc_sockets.discard(ws)
        return ws

    # Validar PIN para teléfonos y agentes receptores Windows (salvo si SCANNER_PIN=public/off)
    if not state.pin_disabled:
        if not pin or not secrets.compare_digest(pin, state.pin):
            await ws.send_json({"type": "auth_error", "message": "PIN de vinculación incorrecto"})
            await ws.close(code=4001, message=b"Invalid PIN")
            return ws

    # 2. Rol: Agente Receptor en PC Windows (receptor_pc.py conectado a Render)
    if role == "pc_agent":
        host_name = request.query.get("host", "PC Windows")
        agent_info = {
            "id": secrets.token_hex(4),
            "host": host_name,
            "ip": _client_ip(request),
            "room": room.room_id,
            "connected_at": datetime.datetime.now().strftime("%H:%M:%S"),
        }
        room.agent_sockets[ws] = agent_info
        await state.broadcast_pcs(room, {"type": "agents", "agents": room.agents_list()})
        try:
            await ws.send_json({"type": "agent_ready", "room": room.room_id, "settings": room.settings})
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except Exception:
                        continue
                    if data.get("type") == "agent_ack":
                        sid = int(data.get("scan_id", 0))
                        pending = state.pending_agent_acks.get(sid)
                        if pending:
                            fut, remaining = pending
                            ok_val = bool(data.get("ok", True))
                            if ok_val and not fut.done():
                                fut.set_result(True)
                            else:
                                remaining -= 1
                                state.pending_agent_acks[sid] = (fut, remaining)
                                if remaining <= 0 and not fut.done():
                                    fut.set_result(False)
                    elif data.get("type") == "ping":
                        await ws.send_json({"type": "pong"})
        finally:
            room.agent_sockets.pop(ws, None)
            await state.broadcast_pcs(room, {"type": "agents", "agents": room.agents_list()})
        return ws

    # 3. Rol: Teléfono Escáner
    remote_ip = _client_ip(request)
    ua = request.headers.get("User-Agent", "")
    dev_name = request.query.get("device") or _friendly_device_name(ua, remote_ip)
    phone_info = {
        "id": secrets.token_hex(4),
        "device": dev_name,
        "ip": remote_ip,
        "room": room.room_id,
        "connected_at": datetime.datetime.now().strftime("%H:%M:%S"),
    }
    room.phone_sockets[ws] = phone_info
    await state.broadcast_pcs(room, {"type": "phones", "phones": room.phones_list()})

    try:
        await ws.send_json(
            {
                "type": "paired",
                "device": dev_name,
                "room": room.room_id,
                "settings": room.settings,
            }
        )
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except Exception:
                    continue
                mtype = data.get("type")
                if mtype == "scan":
                    res = await state.process_scan(
                        code=str(data.get("code", "")),
                        fmt=str(data.get("format", "barcode")),
                        device_name=dev_name,
                        qty=int(data.get("qty", 1)),
                        room_id=room.room_id,
                    )
                    await ws.send_json(
                        {
                            "type": "scan_ack",
                            "req_id": data.get("req_id"),
                            "ok": res.get("ok", False),
                            "entry": res.get("entry"),
                        }
                    )
                elif mtype == "ping":
                    await ws.send_json({"type": "pong"})
    finally:
        room.phone_sockets.pop(ws, None)
        await state.broadcast_pcs(room, {"type": "phones", "phones": room.phones_list()})

    return ws


def create_app(
    http_port: int,
    https_port: int,
    local_ips: list[str],
    ca_crt: Path | None,
    cloud_mode: bool = False,
) -> web.Application:
    app = web.Application()
    app["state"] = ScannerAppState(http_port, https_port, local_ips, ca_crt, cloud_mode=cloud_mode)

    app.router.add_get("/healthz", handle_healthz)
    app.router.add_get("/", handle_index)
    app.router.add_get("/scanner", handle_scanner_page)
    app.router.add_get("/ca.crt", handle_ca_cert)
    app.router.add_get("/manifest.json", handle_manifest)
    app.router.add_get("/sw.js", handle_sw)
    app.router.add_get("/icon-192.png", handle_icon_192)
    app.router.add_get("/icon-512.png", handle_icon_512)

    app.router.add_get("/api/status", handle_status)
    app.router.add_post("/api/settings", handle_update_settings)
    app.router.add_post("/api/test-type", handle_test_type)
    app.router.add_get("/api/firewall/status", handle_firewall_check)
    app.router.add_post("/api/firewall/authorize", handle_firewall_authorize)
    app.router.add_post("/api/pin/regenerate", handle_regenerate_pin)
    app.router.add_post("/api/history/clear", handle_clear_history)
    app.router.add_get("/api/history.csv", handle_export_csv)
    app.router.add_post("/api/scan", handle_http_scan)
    app.router.add_post("/api/phone/disconnect", handle_disconnect_phone)
    app.router.add_post("/api/agent/disconnect", handle_disconnect_agent)
    app.router.add_get("/ws", handle_ws)

    app.router.add_static("/static", STATIC_DIR, show_index=False)
    return app


async def run_servers(http_port: int, https_port: int, open_browser: bool, cloud_mode: bool) -> None:
    if cloud_mode:
        app = create_app(http_port, https_port, ["0.0.0.0"], None, cloud_mode=True)
        state: ScannerAppState = app["state"]
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()

        site = web.TCPSite(runner, host="0.0.0.0", port=http_port)
        await site.start()

        ext_url = os.environ.get("RENDER_EXTERNAL_URL", f"http://0.0.0.0:{http_port}")
        print("=" * 66, flush=True)
        print("  PISTOLA SCANNER — MODO NUBE (RENDER) ACTIVO", flush=True)
        print("=" * 66, flush=True)
        print(f"  Puerto escuchando      : {http_port}", flush=True)
        print(f"  URL Pública            : {ext_url}", flush=True)
        print(f"  PIN de Vinculación     : {state.pin} ({'SCANNER_PIN env' if state.pin_from_env else 'autodefinido'})", flush=True)
        print("  Conecta tu Windows ejecutando Conectar_PC_a_Render.bat", flush=True)
        print("=" * 66, flush=True)

        stop_event = asyncio.Event()
        try:
            await stop_event.wait()
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            await runner.cleanup()
        return

    # Modo Local Wi-Fi (Windows)
    server_crt, server_key, ca_crt, local_ips = ensure_tls_certificates(CERTS_DIR)
    app = create_app(http_port, https_port, local_ips, ca_crt, cloud_mode=False)
    state = app["state"]

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()

    http_site = web.TCPSite(runner, host="0.0.0.0", port=http_port)
    try:
        await http_site.start()
    except OSError:
        pc_url = f"http://localhost:{http_port}"
        print(f"Pistola Scanner ya está en ejecución. Abriendo {pc_url} ...")
        if open_browser:
            webbrowser.open(pc_url)
        await runner.cleanup()
        return

    ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ssl_ctx.load_cert_chain(certfile=str(server_crt), keyfile=str(server_key))
    https_site = web.TCPSite(runner, host="0.0.0.0", port=https_port, ssl_context=ssl_ctx)
    await https_site.start()

    pc_url = f"http://localhost:{http_port}"
    mobile_url = state.scanner_url(include_pin=True)

    print("=" * 66)
    print("  PISTOLA SCANNER WI-FI ACTIVA (MODO LOCAL)")
    print("=" * 66)
    print(f"  Panel de Control en PC : {pc_url}")
    print(f"  URL Escáner Teléfono   : {mobile_url}")
    print(f"  PIN de Vinculación     : {state.pin}")
    print("-" * 66)
    print("  Deja esta ventana abierta o minimizada mientras escaneas.")
    print("  Presiona Ctrl+C para detener el servidor.")
    print("=" * 66)

    if open_browser:
        webbrowser.open(pc_url)

    stop_event = asyncio.Event()
    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await runner.cleanup()


def main() -> None:
    env_port = os.environ.get("PORT")
    is_render_env = bool(os.environ.get("RENDER") or env_port or not IS_WINDOWS)

    parser = argparse.ArgumentParser(description="Servidor Pistola Scanner (Local Wi-Fi o Nube Render)")
    parser.add_argument(
        "--http-port",
        type=int,
        default=int(env_port) if env_port else 8080,
        help="Puerto HTTP principal",
    )
    parser.add_argument("--https-port", type=int, default=8443, help="Puerto HTTPS local para cámara móvil")
    parser.add_argument("--no-browser", action="store_true", help="No abrir navegador al iniciar")
    parser.add_argument("--cloud", action="store_true", default=is_render_env, help="Forzar Modo Nube (Render)")
    args = parser.parse_args()

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    try:
        asyncio.run(
            run_servers(
                http_port=args.http_port,
                https_port=args.https_port,
                open_browser=(not args.no_browser and not args.cloud),
                cloud_mode=args.cloud,
            )
        )
    except KeyboardInterrupt:
        print("\nServidor detenido.")


if __name__ == "__main__":
    main()
