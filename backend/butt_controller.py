"""
Anbindung an die laufende BUTT-Instanz.

* ButtCli          – dünner, asynchroner Wrapper um `butt -a HOST -p PORT <cmd>`
* ServiceManager   – systemd-Status und Neustart des Engine-Dienstes
* ButtController   – hält den synchronisierten Zustand (Status-Polling),
                     erkennt Übergänge (Live, Abbruch, Reconnect, …) und
                     meldet Änderungen/Toasts über Callbacks an den Web-Layer.

Hinweise zur BUTT-CLI (verifiziert am Quelltext, src/butt.cpp):
* Pro Aufruf ist genau EIN Steuerbefehl erlaubt.
* `-s` hat ein optionales Argument → `-a/-p` müssen VOR dem Befehl stehen,
  sonst würde getopt z. B. "-a" als Servername interpretieren.
* Status-Anfragen (-S) werden von BUTT auf ~1/s begrenzt.
* Ausgaben sind per gettext übersetzt → Aufrufe immer mit LC_ALL=C.
* Ein reiner TCP-Portcheck auf 1256 ist tabu: BUTT wartet dann bis zu 5 s
  auf ein Paket und blockiert in der Zeit echte Befehle. Erreichbarkeit
  wird deshalb ausschließlich über erfolgreiche `-S`-Antworten bestimmt.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

from buttrc import ButtConfigWatcher
from settings import Settings

log = logging.getLogger("butt")

MAX_TITLE_LEN = 256
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


# --------------------------------------------------------------------------- #
# Fehler
# --------------------------------------------------------------------------- #
class ButtError(Exception):
    """Fehler mit benutzerfreundlicher (deutscher) Meldung."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class EngineUnreachable(ButtError):
    pass


class StatusRateLimited(ButtError):
    pass


# --------------------------------------------------------------------------- #
# Status
# --------------------------------------------------------------------------- #
@dataclass
class ButtStatus:
    connected: bool = False
    connecting: bool = False
    recording: bool = False
    signal_present: bool = False
    signal_absent: bool = False
    extended: bool = False
    stream_seconds: int = 0
    stream_kbytes: int = 0
    record_seconds: int = 0
    record_kbytes: int = 0
    volume_left: float | None = None
    volume_right: float | None = None
    song: str = ""
    record_path: str = ""
    listeners: int | None = None


def _to_int(value: str, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _to_float(value: str) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_status(text: str) -> ButtStatus:
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            values[key.strip().lower()] = value.strip()

    if "connected" not in values:
        snippet = text.strip().splitlines()[0][:120] if text.strip() else "leere Antwort"
        raise ButtError(f"Unerwartete Antwort von BUTT: {snippet}")

    st = ButtStatus(
        connected=values.get("connected") == "1",
        connecting=values.get("connecting") == "1",
        recording=values.get("recording") == "1",
        signal_present=values.get("signal present") == "1",
        signal_absent=values.get("signal absent") == "1",
        extended="stream seconds" in values,
    )
    if st.extended:
        st.stream_seconds = _to_int(values.get("stream seconds", "0"))
        st.stream_kbytes = _to_int(values.get("stream kbytes", "0"))
        st.record_seconds = _to_int(values.get("record seconds", "0"))
        st.record_kbytes = _to_int(values.get("record kbytes", "0"))
        st.volume_left = _to_float(values.get("volume left", ""))
        st.volume_right = _to_float(values.get("volume right", ""))
        st.song = values.get("song", "")
        st.record_path = values.get("record path", "")
        if "listeners" in values:
            n = _to_int(values["listeners"], -1)
            st.listeners = n if n >= 0 else None
    return st


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
class ButtCli:
    def __init__(self, settings: Settings, port: int | None = None) -> None:
        self.s = settings
        self.port = port or settings.butt_port
        self.binary = settings.butt_bin
        self._lock = asyncio.Lock()  # Command-Server nimmt Verbindungen seriell an
        self._env = {**os.environ, "LC_ALL": "C", "LANG": "C", "LANGUAGE": "C"}

    async def run(self, *args: str, timeout: float | None = None) -> str:
        cmd = [self.binary, "-a", self.s.butt_host, "-p", str(self.port), *args]
        timeout = timeout or self.s.cmd_timeout
        async with self._lock:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    env=self._env,
                )
            except FileNotFoundError as exc:
                raise EngineUnreachable(
                    f"BUTT-Programm nicht gefunden ({self.binary}). BUTT_BIN prüfen."
                ) from exc
            except PermissionError as exc:
                raise EngineUnreachable(f"BUTT-Programm nicht ausführbar ({self.binary})") from exc

            try:
                out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError as exc:
                proc.kill()
                await proc.wait()
                raise EngineUnreachable("BUTT antwortet nicht (Zeitüberschreitung)") from exc

        out = out_b.decode("utf-8", errors="replace")
        if "No butt instance running" in out:
            raise EngineUnreachable(
                f"Keine BUTT-Instanz auf {self.s.butt_host}:{self.port} erreichbar"
            )
        if "one status packet per second" in out:
            raise StatusRateLimited("Status-Rate-Limit")
        if "versions do not match" in out:
            raise ButtError("BUTT-Client und laufende BUTT-Version passen nicht zusammen")
        if proc.returncode != 0:
            first = out.strip().splitlines()[0] if out.strip() else f"Exit-Code {proc.returncode}"
            raise ButtError(f"BUTT-Befehl fehlgeschlagen: {first[:160]}")
        return out

    async def status(self) -> ButtStatus:
        return parse_status(await self.run("-S", timeout=min(self.s.cmd_timeout, 3.0)))

    async def connect(self, server: str | None) -> None:
        if server:
            await self.run("-s", server)
        else:
            await self.run("-s")  # optionales Argument fehlt → aktueller Server

    async def disconnect(self) -> None:
        await self.run("-d")

    async def update_song(self, title: str) -> None:
        await self.run("-u", title)


# --------------------------------------------------------------------------- #
# systemd
# --------------------------------------------------------------------------- #
class ServiceManager:
    def __init__(self, settings: Settings, service: str | None = None, restart_cmd: str | None = None) -> None:
        self.service = settings.butt_service if service is None else service
        self.restart_cmd = settings.restart_cmd if restart_cmd is None else restart_cmd

    async def query(self) -> dict:
        if not self.service:
            return {"name": None, "active": "disabled", "sub": None}
        try:
            proc = await asyncio.create_subprocess_exec(
                "systemctl", "show", self.service,
                "--property=ActiveState,SubState,LoadState", "--no-pager",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env={**os.environ, "LC_ALL": "C"},
            )
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=3.0)
        except (FileNotFoundError, asyncio.TimeoutError, OSError):
            return {"name": self.service, "active": "unknown", "sub": None}

        props = dict(
            line.split("=", 1) for line in out_b.decode(errors="replace").splitlines() if "=" in line
        )
        active = props.get("ActiveState", "unknown")
        if props.get("LoadState") == "not-found":
            active = "not-found"
        return {"name": self.service, "active": active, "sub": props.get("SubState")}

    async def restart(self) -> tuple[bool, str]:
        if not self.restart_cmd:
            return False, "Kein Neustart-Befehl konfiguriert (BUTT_RESTART_CMD)"
        try:
            proc = await asyncio.create_subprocess_exec(
                *shlex.split(self.restart_cmd),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env={**os.environ, "LC_ALL": "C"},
            )
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=30.0)
        except FileNotFoundError:
            return False, "Neustart-Befehl nicht gefunden"
        except asyncio.TimeoutError:
            return False, "Neustart dauert zu lange (Zeitüberschreitung)"

        out = out_b.decode(errors="replace").strip()
        if proc.returncode == 0:
            return True, "Neustart ausgelöst"
        if "password is required" in out or "a terminal is required" in out:
            return False, "Keine Berechtigung für den Neustart – sudoers-Regel fehlt (siehe README)"
        return False, f"Neustart fehlgeschlagen: {out.splitlines()[0][:160] if out else proc.returncode}"


# --------------------------------------------------------------------------- #
# Controller / Zustand
# --------------------------------------------------------------------------- #
ChangeCallback = Callable[[], None]
ToastCallback = Callable[[str, str], None]  # (level, message)


class _Pending:
    """Optimistischer Zwischenzustand nach einem Befehl, bis BUTT ihn bestätigt."""

    __slots__ = ("action", "deadline")

    def __init__(self, action: str, seconds: float) -> None:
        self.action = action
        self.deadline = time.monotonic() + seconds

    @property
    def expired(self) -> bool:
        return time.monotonic() > self.deadline


class ButtController:
    def __init__(
        self,
        settings: Settings,
        on_change: ChangeCallback,
        on_toast: ToastCallback,
        *,
        slot: int = 1,
        port: int | None = None,
        service: str | None = None,
        restart_cmd: str | None = None,
        selected: str | None = None,
    ) -> None:
        """slot 1 = Hauptinstanz, slot 2 = zweiter Server (darf „kein Server“ wählen)."""
        self.s = settings
        self.slot = slot
        self.label = "" if slot == 1 else "Server 2: "
        self.port = port or settings.butt_port
        self.cli = ButtCli(settings, self.port)
        self.service = ServiceManager(settings, service, restart_cmd)
        # Profil-Liste kommt immer aus der Haupt-Konfiguration (Instanz 2 nutzt eine Kopie)
        self.config = ButtConfigWatcher(settings.butt_config)
        self._on_change = on_change
        self._toast = lambda level, message: on_toast(level, f"{self.label}{message}")

        # Engine
        self.reachable: bool | None = None  # None = noch unbekannt
        self.error: str | None = None
        self._failures = 0
        self._seen_ok = False
        self.service_info: dict = {"name": self.service.service or None, "active": "unknown", "sub": None}
        self.restarting = False
        self._restart_deadline = 0.0

        # Stream
        self.status: ButtStatus | None = None
        self.stream_state: str | None = None  # live | connecting | disconnected
        self.active_server: str | None = None
        cfg = self.config.config
        if selected and cfg.has_server(selected):
            self.selected_server: str | None = selected
        else:
            self.selected_server = cfg.selected if slot == 1 else None
        self._pending_stream: _Pending | None = None
        self._connecting_since: float | None = None
        self._connect_warned = False
        self._live_since: float | None = None  # Fallback-Timer für alte BUTT-Versionen
        self.recent_titles: deque[str] = deque(maxlen=8)

        self._poke = asyncio.Event()
        self._last_status_at = 0.0
        self._tasks: list[asyncio.Task] = []

    # ------------------------------------------------------------------ #
    # Lebenszyklus
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._poll_loop(), name="butt-poll"),
            asyncio.create_task(self._service_loop(), name="butt-service"),
        ]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def poke(self) -> None:
        """Nächsten Status so früh wie möglich abfragen (Rate-Limit beachtet)."""
        self._poke.set()

    def _changed(self) -> None:
        try:
            self._on_change()
        except Exception:  # pragma: no cover – Web-Layer darf Poller nie töten
            log.exception("on_change callback failed")

    # ------------------------------------------------------------------ #
    # Polling
    # ------------------------------------------------------------------ #
    async def _poll_loop(self) -> None:
        while True:
            try:
                try:
                    await asyncio.wait_for(self._poke.wait(), timeout=self.s.poll_interval)
                except asyncio.TimeoutError:
                    pass
                self._poke.clear()
                gap = time.monotonic() - self._last_status_at
                if gap < 1.05:
                    await asyncio.sleep(1.05 - gap)
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Unerwarteter Fehler im Status-Poller")
                await asyncio.sleep(1.0)

    async def _poll_once(self) -> None:
        if self.config.refresh():
            cfg = self.config.config
            self._fix_selection()
            log.info("BUTT-Konfiguration neu geladen (%d Server)", len(cfg.servers))
            self._changed()

        self._last_status_at = time.monotonic()
        try:
            st = await self.cli.status()
        except StatusRateLimited:
            return
        except ButtError as exc:
            self._mark_unreachable(exc.message)
        else:
            self._apply_status(st)

        self._check_pending()
        self._changed()

    def _mark_unreachable(self, message: str) -> None:
        self._failures += 1
        self.error = message
        if self.restarting:
            if time.monotonic() > self._restart_deadline:
                self.restarting = False
                self.reachable = False
                self._toast("error", "BUTT ist nach dem Neustart nicht erreichbar")
            return
        if self.reachable is None:
            self.reachable = False
        elif self.reachable and self._failures >= 2:
            self.reachable = False
            log.warning("BUTT nicht erreichbar: %s", message)
            self._toast("error", f"BUTT antwortet nicht – {message}")
        if self.reachable is False:
            self.stream_state = None
            self._pending_stream = None
            self._live_since = None

    def _apply_status(self, st: ButtStatus) -> None:
        now = time.monotonic()
        recovered = self.reachable is False and self._seen_ok
        self.reachable = True
        self._failures = 0
        self.error = None
        if self.restarting:
            self.restarting = False
            self._toast("success", "BUTT wurde neu gestartet")
        elif recovered:
            self._toast("success", "BUTT ist wieder erreichbar")
        first = not self._seen_ok
        self._seen_ok = True

        new_state = "live" if st.connected else "connecting" if st.connecting else "disconnected"
        prev_state = self.stream_state
        pending = self._pending_stream.action if self._pending_stream else None

        # --- Stream-Übergänge -------------------------------------------
        if prev_state == "live" and new_state != "live":
            if pending == "disconnect":
                self._toast("info", "Sendung beendet")
            elif new_state == "connecting":
                self._toast("warning", "Verbindung unterbrochen – BUTT verbindet neu …")
            else:
                self._toast("error", "Sendung abgebrochen – Verbindung zum Server verloren")
        if new_state == "live" and prev_state not in (None, "live"):
            target = self.active_server or self.selected_server
            self._toast("success", f"Auf Sendung{f' bei {target}' if target else ''}")
        if new_state == "live" and first and self.active_server is None:
            self.active_server = self.selected_server  # z. B. Auto-Connect beim BUTT-Start

        if new_state == "connecting":
            if self._connecting_since is None:
                self._connecting_since = now
                self._connect_warned = False
            elif not self._connect_warned and now - self._connecting_since > self.s.connect_timeout:
                self._connect_warned = True
                self._toast("warning", "Verbindungsaufbau dauert ungewöhnlich lange – Server erreichbar?")
        else:
            self._connecting_since = None

        if new_state == "live" and self._live_since is None:
            self._live_since = now - (st.stream_seconds if st.extended else 0)
        elif new_state != "live":
            self._live_since = None

        # --- Pending auflösen -------------------------------------------
        if pending == "connect" and new_state in ("connecting", "live"):
            self._pending_stream = None
        elif pending == "disconnect" and new_state == "disconnected":
            self._pending_stream = None

        if new_state == "disconnected" and self._pending_stream is None:
            self.active_server = None if prev_state == "live" else self.active_server

        self.stream_state = new_state
        self.status = st

    def _check_pending(self) -> None:
        if self._pending_stream and self._pending_stream.expired:
            action = self._pending_stream.action
            self._pending_stream = None
            if action == "connect" and self.stream_state == "disconnected":
                self._toast("error", "BUTT hat keine Verbindung aufgebaut – Server-Profil und Audio-Gerät prüfen")
            elif action == "disconnect" and self.stream_state == "live":
                self._toast("warning", "BUTT hat den Stream nicht getrennt")

    async def _service_loop(self) -> None:
        while True:
            try:
                info = await self.service.query()
                if info != self.service_info:
                    self.service_info = info
                    self._changed()
                await asyncio.sleep(1.5 if self.restarting else 5.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Service-Abfrage fehlgeschlagen")
                await asyncio.sleep(5.0)

    # ------------------------------------------------------------------ #
    # Befehle
    # ------------------------------------------------------------------ #
    def _require_engine(self) -> None:
        if self.restarting:
            raise ButtError("BUTT wird gerade neu gestartet", 409)
        if not self.reachable:
            raise ButtError("BUTT ist nicht erreichbar", 503)

    @property
    def is_active(self) -> bool:
        """Sendet, verbindet oder hat gerade einen Verbindungsbefehl bekommen."""
        return self.stream_state in ("live", "connecting") or bool(
            self._pending_stream and self._pending_stream.action == "connect"
        )

    async def connect(self, server: str | None = None) -> None:
        self._require_engine()
        if self.stream_state in ("live", "connecting") or (
            self._pending_stream and self._pending_stream.action == "connect"
        ):
            raise ButtError("Stream ist bereits aktiv", 409)
        cfg = self.config.config
        name = server or self.selected_server
        if self.slot != 1 and not name:
            raise ButtError("Kein zweiter Server gewählt", 409)
        if name and cfg.servers and not cfg.has_server(name):
            raise ButtError(f"Unbekanntes Server-Profil „{name}“", 404)
        await self.cli.connect(name)
        self.active_server = name
        self._pending_stream = _Pending("connect", 8.0)
        self._changed()
        self.poke()

    async def disconnect(self) -> None:
        self._require_engine()
        await self.cli.disconnect()
        self._pending_stream = _Pending("disconnect", 6.0)
        self._changed()
        self.poke()

    async def update_song(self, title: str) -> str:
        self._require_engine()
        clean = _CONTROL_CHARS.sub(" ", title).strip()
        clean = re.sub(r"\s{2,}", " ", clean)[:MAX_TITLE_LEN]
        if not clean:
            raise ButtError("Titel darf nicht leer sein", 422)
        await self.cli.update_song(clean)
        if clean in self.recent_titles:
            self.recent_titles.remove(clean)
        self.recent_titles.appendleft(clean)
        if self.status:
            self.status.song = clean  # sofort anzeigen, Poll bestätigt
        self._changed()
        self.poke()
        return clean

    def _fix_selection(self) -> None:
        cfg = self.config.config
        if self.selected_server is not None and cfg.has_server(self.selected_server):
            return
        self.selected_server = cfg.selected if self.slot == 1 else None

    def select_server(self, name: str | None) -> None:
        cfg = self.config.config
        if name is None and self.slot == 1:
            raise ButtError("Für Server 1 muss ein Profil gewählt sein", 422)
        if name is not None and not cfg.has_server(name):
            raise ButtError(f"Unbekanntes Server-Profil „{name}“", 404)
        if self.stream_state in ("live", "connecting"):
            raise ButtError("Server kann nur im getrennten Zustand gewechselt werden", 409)
        self.selected_server = name
        self._changed()

    def reload_config(self) -> None:
        self.config.config.mtime = None  # Neuladen erzwingen
        self.config.refresh()
        self._fix_selection()
        self._changed()

    async def restart_engine(self) -> None:
        if self.restarting:
            raise ButtError("Neustart läuft bereits", 409)
        # Eine antwortende Engine mitten in der Sendung neu zu starten wäre fatal
        if self.reachable and self.stream_state in ("live", "connecting"):
            raise ButtError("Stream läuft – bitte zuerst beenden", 409)
        self.restarting = True
        self._restart_deadline = time.monotonic() + 25.0
        self._changed()
        ok, message = await self.service.restart()
        if not ok:
            self.restarting = False
            self._changed()
            raise ButtError(message, 500)
        # Zustände zurücksetzen, damit der Neustart keine "unerwartet"-Toasts erzeugt
        self.stream_state = None
        self._pending_stream = None
        self.active_server = None
        self._changed()
        self.poke()

    # ------------------------------------------------------------------ #
    # Snapshot für das Frontend
    # ------------------------------------------------------------------ #
    @property
    def butt_levels(self) -> tuple[float, float] | None:
        """Pegel aus BUTTs Status (nur ~1 Hz) – Fallback fürs VU-Meter."""
        st = self.status
        if not self.reachable or st is None or st.volume_left is None or st.volume_right is None:
            return None
        return st.volume_left, st.volume_right

    def _effective_stream_state(self) -> str:
        if self.restarting:
            return "restarting"
        if not self.reachable:
            return "offline"
        p = self._pending_stream.action if self._pending_stream else None
        if p == "connect" and self.stream_state in (None, "disconnected"):
            return "connecting"
        if p == "disconnect" and self.stream_state in ("live", "connecting"):
            return "disconnecting"
        return self.stream_state or "disconnected"

    def snapshot(self) -> dict:
        st = self.status or ButtStatus()
        now = time.monotonic()
        live_secs = int(now - self._live_since) if self._live_since is not None else 0
        stream_state = self._effective_stream_state()
        servers = self.config.config.to_dict()
        servers["selected"] = self.selected_server
        return {
            "engine": {
                "reachable": bool(self.reachable),
                "known": self.reachable is not None,
                "error": self.error,
                "restarting": self.restarting,
                "binary": self.cli.binary,
                "host": self.s.butt_host,
                "port": self.port,
                "service": self.service_info,
                "restart_available": bool(self.service.restart_cmd),
            },
            "stream": {
                "state": stream_state,
                "seconds": (st.stream_seconds if st.extended else live_secs) if stream_state in ("live", "disconnecting") else 0,
                "kbytes": st.stream_kbytes if st.extended else None,
                "server": self.active_server if stream_state in ("live", "connecting", "disconnecting") else None,
                "listeners": st.listeners if stream_state == "live" else None,
                "signal_present": st.signal_present,
                "signal_absent": st.signal_absent,
            },
            "song": st.song or None,
            "recent_titles": list(self.recent_titles),
            "servers": servers,
        }
