"""
BUTT Web Control – FastAPI-Einstiegspunkt.

REST  : Befehle (Stream, Abhören, Metadaten, Server, Engine-Neustart)
WS    : /ws – Zustand (bei Änderung), Toasts (sofort), VU-Frames (METER_HZ)
Static: / – Frontend aus ../frontend

Start:  python main.py      (oder: uvicorn main:app --host 0.0.0.0 --port 8080)
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import itertools
import json
import logging
import re
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from audio_meter import AudioMeter
from butt_controller import MAX_TITLE_LEN, ButtController, ButtError
from monitor import Monitor, MonitorError
from settings import settings

APP_VERSION = "1.0.0"

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("web")


def _dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


# --------------------------------------------------------------------------- #
# WebSocket-Hub
# --------------------------------------------------------------------------- #
class ClientConn:
    """Pro Client: Event-Queue (verlustfrei) + Meter-Slot (nur neuester Frame).

    Langsame Clients (WLAN-Tablet) bekommen so nie einen Meter-Rückstau,
    Zustände und Toasts gehen trotzdem nicht verloren.
    """

    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.events: deque[str] = deque(maxlen=128)
        self.meter: str | None = None
        self.wake = asyncio.Event()

    def push_event(self, text: str) -> None:
        self.events.append(text)
        self.wake.set()

    def push_meter(self, text: str) -> None:
        self.meter = text
        self.wake.set()

    async def run_sender(self) -> None:
        while True:
            await self.wake.wait()
            self.wake.clear()
            while self.events:
                await asyncio.wait_for(self.ws.send_text(self.events.popleft()), timeout=5.0)
            if self.meter is not None:
                frame, self.meter = self.meter, None
                await asyncio.wait_for(self.ws.send_text(frame), timeout=5.0)


class Hub:
    def __init__(self) -> None:
        self.clients: set[ClientConn] = set()
        self.dirty = True
        self._toast_ids = itertools.count(1)

    def mark_dirty(self) -> None:
        self.dirty = True

    def broadcast(self, text: str) -> None:
        for c in self.clients:
            c.push_event(text)

    def broadcast_meter(self, text: str) -> None:
        for c in self.clients:
            c.push_meter(text)

    def toast(self, level: str, message: str) -> None:
        log.info("toast[%s] %s", level, message)
        self.broadcast(_dumps({"type": "toast", "id": next(self._toast_ids), "level": level, "message": message}))


def monitor_url_source() -> str:
    if _ui_state.get("stream_url"):
        return "manuell"
    if settings.monitor_stream_url:
        return "Konfiguration"
    return "Server-Profil"


def monitor_url() -> str | None:
    """Abhör-Adresse: in der Oberfläche eingetragen > Konfiguration > aus dem Server-Profil."""
    if _ui_state.get("stream_url"):
        return _ui_state["stream_url"]
    if settings.monitor_stream_url:
        return settings.monitor_stream_url
    name = controller.active_server or controller.selected_server
    srv = next((s for s in controller.config.config.servers if s.name == name), None)
    if srv is None or not srv.address:
        return None
    host = re.sub(r"^[a-z]+://", "", srv.address.strip(), flags=re.I).rstrip("/")
    scheme = "https" if srv.tls else "http"
    port = f":{srv.port}" if srv.port else ""
    if srv.type == "Shoutcast":
        path = "/;"
    else:
        mount = srv.mount or "/"
        path = mount if mount.startswith("/") else f"/{mount}"
    return f"{scheme}://{host}{port}{path}"


def on_controller_change() -> None:
    hub.mark_dirty()
    monitor.notify_stream_state(controller._effective_stream_state())  # noqa: SLF001


# --- gemerkte Server-Auswahl (überlebt Neustarts) -----------------------------
def load_ui_state() -> dict:
    try:
        return json.loads(settings.state_file.read_text())
    except (OSError, ValueError):
        return {}


def save_ui_state() -> None:
    _ui_state["slot1"] = controller.selected_server
    _ui_state["slot2"] = controller2.selected_server if controller2 else None
    try:
        settings.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = settings.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(_ui_state))
        tmp.replace(settings.state_file)
    except OSError as exc:
        log.warning("Auswahl konnte nicht gespeichert werden: %s", exc)


_ui_state = load_ui_state()
hub = Hub()
meter = AudioMeter(settings)
controller = ButtController(
    settings, on_change=on_controller_change, on_toast=hub.toast, selected=_ui_state.get("slot1"),
)
controller2: ButtController | None = (
    ButtController(
        settings, on_change=hub.mark_dirty, on_toast=hub.toast,
        slot=2, port=settings.butt2_port, service=settings.butt2_service,
        restart_cmd=settings.butt2_restart_cmd, selected=_ui_state.get("slot2"),
    )
    if settings.butt2_enabled
    else None
)
monitor = Monitor(settings, get_stream_url=monitor_url, on_change=hub.mark_dirty)


def slots() -> list[ButtController]:
    return [c for c in (controller, controller2) if c is not None]


def _ui_build() -> str:
    """Fingerabdruck der Frontend-Dateien: ändert er sich (Update), laden
    offene Browser – z. B. der Kiosk am Pi – die Oberfläche selbst neu."""
    digest = hashlib.sha1()
    try:
        for path in sorted(settings.frontend_dir.glob("*")):
            if path.is_file():
                digest.update(path.name.encode())
                digest.update(path.read_bytes())
    except OSError:
        pass
    return digest.hexdigest()[:12]


UI_BUILD = _ui_build()


def meter_gain_db() -> float:
    """Verstärkung, die BUTT nach dem Eingang noch draufgibt (fürs Sendepegel-Meter)."""
    g = controller.config.config.gain
    if not settings.meter_include_butt_gain or g is None or g.muted:
        return 0.0
    return g.total_db


def build_state() -> dict:
    snap = controller.snapshot()
    snap["monitor"] = monitor.snapshot()
    snap["monitor"]["stream_url"] = monitor_url()
    snap["monitor"]["stream_url_source"] = monitor_url_source()
    if controller2 is not None:
        s2 = controller2.snapshot()
        snap["second"] = {
            "enabled": True,
            "selected": controller2.selected_server,
            "engine": s2["engine"],
            "stream": s2["stream"],
        }
    else:
        snap["second"] = {"enabled": False}
    m = meter.status
    if not meter.running and settings.meter_butt_fallback and controller.butt_levels is not None:
        m["fallback"] = "butt"
    else:
        m["fallback"] = None
    snap["meter"] = m
    g = controller.config.config.gain
    snap["level"] = {
        "butt": g.to_dict() if g else None,
        "meter_gain_db": meter_gain_db(),
        # Meter zeigt den Sendepegel (Eingang + BUTT-Gain) statt nur den Eingang
        "meter_is_stream": bool(settings.meter_include_butt_gain and g is not None and not g.muted),
    }
    snap["station"] = settings.station_name
    snap["server_time"] = time.time()
    snap["version"] = APP_VERSION
    return snap


def state_message() -> str:
    return _dumps({"type": "state", "data": build_state()})


async def broadcast_loop() -> None:
    """Taktgeber: VU-Frames mit METER_HZ, Zustand bei Änderung (gebündelt)."""
    loop = asyncio.get_running_loop()
    interval = 1.0 / settings.meter_hz
    next_tick = loop.time()
    meter_version = -1
    last_fallback_at = 0.0

    while True:
        try:
            if meter.status_version != meter_version:
                meter_version = meter.status_version
                hub.mark_dirty()
            if hub.dirty:
                hub.dirty = False
                if hub.clients:
                    hub.broadcast(state_message())

            frame = meter.read(meter_gain_db()) if meter.running else None
            if frame is not None:
                frame["s"] = "dev"
            elif not meter.running and settings.meter_butt_fallback:
                levels = controller.butt_levels
                now = loop.time()
                if levels is not None and now - last_fallback_at >= 0.25:
                    last_fallback_at = now
                    frame = meter.frame([levels[0], levels[1]], [levels[0], levels[1]])
                    frame["s"] = "butt"
            if frame is not None and hub.clients:
                frame["type"] = "m"
                hub.broadcast_meter(_dumps(frame))
        except Exception:
            log.exception("Fehler im Broadcast-Loop")

        next_tick += interval
        delay = next_tick - loop.time()
        if delay < -0.5:  # stark verspätet (z. B. nach Suspend) → neu einphasen
            next_tick = loop.time()
            delay = 0
        await asyncio.sleep(max(0.0, delay))


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #
@asynccontextmanager
async def lifespan(_: FastAPI):
    log.info(
        "BUTT Web Control %s – BUTT: %s @ %s:%d, Config: %s, Audio: %s",
        APP_VERSION, settings.butt_bin, settings.butt_host, settings.butt_port,
        settings.butt_config, settings.audio_device or "Standard",
    )
    meter.start()
    await controller.start()
    if controller2 is not None:
        await controller2.start()
    await monitor.start()
    task = asyncio.create_task(broadcast_loop(), name="broadcast")
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await monitor.stop()
        await controller.stop()
        if controller2 is not None:
            await controller2.stop()
        await asyncio.to_thread(meter.stop)


app = FastAPI(title="BUTT Web Control", version=APP_VERSION, lifespan=lifespan, docs_url="/api/docs", redoc_url=None)


def _token_ok(token: str | None) -> bool:
    if not settings.web_token:
        return True
    return bool(token) and hmac.compare_digest(token, settings.web_token)


@app.middleware("http")
async def auth_and_cache(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/") and not path.startswith("/api/docs") and path != "/api/openapi.json":
        token = request.headers.get("x-token") or request.query_params.get("token")
        if not _token_ok(token):
            return JSONResponse({"detail": "Nicht autorisiert"}, status_code=401)
    response = await call_next(request)
    if not path.startswith("/api/"):
        # Kiosk-Browser sollen nach Updates nie alte JS/CSS-Stände behalten
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.exception_handler(ButtError)
async def butt_error_handler(_: Request, exc: ButtError):
    return JSONResponse({"detail": exc.message}, status_code=exc.status_code)


@app.exception_handler(MonitorError)
async def monitor_error_handler(_: Request, exc: MonitorError):
    return JSONResponse({"detail": exc.message}, status_code=exc.status_code)


# --- Modelle ----------------------------------------------------------------
class StreamStartBody(BaseModel):
    server: str | None = Field(default=None, max_length=200)


class MetadataBody(BaseModel):
    title: str = Field(min_length=1, max_length=MAX_TITLE_LEN * 2)


class SelectServerBody(BaseModel):
    name: str | None = Field(default=None, max_length=200)  # Server 2: None = kein zweiter Server
    slot: int = Field(default=1, ge=1, le=2)


class MonitorModeBody(BaseModel):
    mode: str = Field(pattern="^(off|input|live)$")


class MonitorVolumeBody(BaseModel):
    volume: int = Field(ge=0, le=100)


class InputVolumeBody(BaseModel):
    volume: int = Field(ge=0, le=150)


class MonitorUrlBody(BaseModel):
    url: str | None = Field(default=None, max_length=500)  # leer/None = automatisch


class MonitorMuteBody(BaseModel):
    muted: bool


def _ok(**extra: Any) -> dict:
    return {"ok": True, **extra}


# --- REST -------------------------------------------------------------------
@app.get("/api/state")
async def get_state():
    return build_state()


@app.get("/api/health")
async def health():
    snap = controller.snapshot()
    return {
        "ok": True,
        "version": APP_VERSION,
        "engine_reachable": snap["engine"]["reachable"],
        "engine_service": snap["engine"]["service"],
        "stream": snap["stream"]["state"],
        "stream2": controller2.snapshot()["stream"]["state"] if controller2 else None,
        "monitor": monitor.snapshot(),
        "meter": meter.status,
        "clients": len(hub.clients),
    }


@app.post("/api/stream/start")
async def stream_start(body: StreamStartBody | None = None):
    """Startet Server 1 und – falls gewählt – Server 2 gleichzeitig."""
    started: list[int] = []
    errors: list[tuple[ButtController, ButtError]] = []
    for ctrl in slots():
        if ctrl.slot == 2 and not ctrl.selected_server:
            continue
        if ctrl.is_active:
            continue
        try:
            await ctrl.connect(body.server if (body and ctrl.slot == 1) else None)
            started.append(ctrl.slot)
        except ButtError as exc:
            errors.append((ctrl, exc))
    if not started and errors:
        raise errors[0][1]
    for ctrl, exc in errors:
        hub.toast("warning", f"{ctrl.label or 'Server 1: '}{exc.message}")
    return _ok(started=started)


@app.post("/api/stream/stop")
async def stream_stop():
    """Trennt alle laufenden Streams (Server 1 und 2)."""
    if controller2 is not None and controller2.is_active:
        try:
            await controller2.disconnect()
        except ButtError as exc:
            hub.toast("warning", f"Server 2: {exc.message}")
        if not controller.is_active:
            return _ok()
    await controller.disconnect()
    return _ok()


@app.post("/api/monitor/mode")
async def monitor_mode(body: MonitorModeBody):
    await monitor.set_mode(body.mode)
    return _ok(mode=body.mode)


@app.post("/api/monitor/volume")
async def monitor_volume(body: MonitorVolumeBody):
    volume = await monitor.set_volume(body.volume)
    return _ok(volume=volume)


@app.post("/api/input/volume")
async def input_volume(body: InputVolumeBody):
    volume = await monitor.set_input_volume(body.volume)
    return _ok(volume=volume)


@app.post("/api/monitor/url")
async def monitor_set_url(body: MonitorUrlBody):
    url = (body.url or "").strip()
    if url and not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I):
        url = "http://" + url  # "segenswelle.de:8000/mount" reicht als Eingabe
    if url and not re.match(r"^https?://[^\s/:]+(:\d+)?(/\S*)?$", url, re.I):
        raise ButtError("Bitte eine gültige Adresse eingeben, z. B. http://server:8000/mount", 422)
    _ui_state["stream_url"] = url or None
    save_ui_state()
    hub.mark_dirty()
    monitor.poke()  # läuft „Live-Stream“ gerade, wird sofort neu verbunden
    return _ok(url=monitor_url(), source=monitor_url_source())


@app.post("/api/monitor/mute")
async def monitor_mute(body: MonitorMuteBody):
    await monitor.set_mute(body.muted)
    return _ok(muted=body.muted)


@app.post("/api/metadata")
async def metadata(body: MetadataBody):
    title = await controller.update_song(body.title)
    return _ok(title=title)


@app.post("/api/servers/select")
async def select_server(body: SelectServerBody):
    if body.slot == 2:
        if controller2 is None:
            raise ButtError("Zweiter Server ist nicht aktiviert (BUTT2_ENABLED)", 404)
        if body.name and body.name == controller.selected_server:
            raise ButtError("Server 2 muss ein anderes Profil sein als Server 1", 409)
        controller2.select_server(body.name)
    else:
        if not body.name:
            raise ButtError("Bitte ein Server-Profil wählen", 422)
        controller.select_server(body.name)
        if controller2 is not None and controller2.selected_server == body.name:
            controller2.select_server(None)  # nie zweimal auf denselben Mount senden
    save_ui_state()
    return _ok(selected=body.name, slot=body.slot)


@app.post("/api/servers/reload")
async def reload_servers():
    for ctrl in slots():
        ctrl.reload_config()
    return _ok(servers=controller.snapshot()["servers"])


@app.post("/api/engine/restart")
async def engine_restart():
    for ctrl in slots():
        if ctrl.reachable and ctrl.is_active:
            raise ButtError("Stream läuft – bitte zuerst beenden", 409)
    await controller.restart_engine()
    if controller2 is not None:
        try:
            await controller2.restart_engine()
        except ButtError as exc:
            hub.toast("warning", f"Server 2: {exc.message}")
    hub.toast("info", "BUTT-Engine wird neu gestartet …")
    return _ok()


# --- WebSocket --------------------------------------------------------------
@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if not _token_ok(ws.query_params.get("token")):
        await ws.close(code=4401)
        return
    await ws.accept()
    client = ClientConn(ws)
    hub.clients.add(client)
    client.push_event(_dumps({
        "type": "hello",
        "version": APP_VERSION,
        "build": UI_BUILD,
        "meter_hz": settings.meter_hz,
        "clip_dbfs": settings.clip_dbfs,
    }))
    client.push_event(state_message())
    sender = asyncio.create_task(client.run_sender(), name="ws-sender")
    try:
        while True:
            receive = asyncio.create_task(ws.receive_text())
            done, _ = await asyncio.wait({receive, sender}, return_when=asyncio.FIRST_COMPLETED)
            if sender in done:  # Senden fehlgeschlagen → Verbindung tot
                receive.cancel()
                break
            msg = receive.result()
            if msg == "ping":
                client.push_event(_dumps({"type": "pong", "t": time.time()}))
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001
        log.debug("WebSocket beendet: %s", exc)
    finally:
        hub.clients.discard(client)
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)


# --- Frontend ---------------------------------------------------------------
if settings.frontend_dir.is_dir():
    app.mount("/", StaticFiles(directory=settings.frontend_dir, html=True), name="ui")
else:
    log.error("Frontend-Verzeichnis fehlt: %s", settings.frontend_dir)

    @app.get("/", response_class=HTMLResponse)
    async def no_frontend():
        return f"<h1>BUTT Web Control</h1><p>Frontend nicht gefunden: {settings.frontend_dir}</p>"


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=settings.web_host,
        port=settings.web_port,
        log_level=settings.log_level,
        ws_ping_interval=10,
        ws_ping_timeout=10,
        access_log=settings.log_level == "debug",
    )
