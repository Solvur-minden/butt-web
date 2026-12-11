"""
Abhören über den Kopfhörerausgang (AUX, 3,5 mm) des Raspberry Pi.

Modi
  off    – nichts
  input  – Eingang direkt: PipeWire-Loopback (pactl module-loopback), ~20 ms
  live   – echter Live-Stream vom Server: ffmpeg → PipeWire (Pulse-Protokoll).
           Hört sich an wie bei den Hörern, also mit einigen Sekunden Verzögerung.

Lautstärke und Stumm steuern direkt den AUX-Ausgang (pactl set-sink-volume),
weil dieser Ausgang nur zum Abhören dient. Die Einstellung merkt sich PipeWire.

Benötigt auf dem Pi: PipeWire mit pipewire-pulse, pactl (pulseaudio-utils), ffmpeg.
Alle Fehler landen im Status (state/detail) – die Web-App läuft immer weiter.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import deque
from typing import Callable

from settings import Settings

log = logging.getLogger("monitor")

MODES = ("off", "input", "live")
MARKER = "butt_web_direct"  # kennzeichnet unsere Loopback-Module (Aufräumen nach Absturz)
LIVE_STABLE_AFTER = 2.5  # s ohne Abbruch → "läuft"
LIVE_RETRY = 3.0  # s bis zum nächsten Versuch
DISCOVERY_POLL = 4.0  # s – volle Geräteabfrage, wenn keine Live-Meldungen kommen
DISCOVERY_IDLE = 20.0  # s – volle Geräteabfrage, solange `pactl subscribe` läuft
SUBSCRIBE_RE = re.compile(r"Event '(\w+)' on (sink|source|server|card) #?(\d*)")


class MonitorError(Exception):
    def __init__(self, message: str, status_code: int = 503) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class Monitor:
    def __init__(
        self,
        settings: Settings,
        get_stream_url: Callable[[], str | None],
        on_change: Callable[[], None],
    ) -> None:
        self.s = settings
        self._get_url = get_stream_url
        self._on_change = on_change
        self._env = {**os.environ, "LC_ALL": "C", "LANG": "C"}

        mode = (settings.monitor_default_mode or "off").lower()
        self.mode = mode if mode in MODES else "off"
        self.state = "off"  # off | starting | running | waiting | error
        self.detail: str | None = None
        self.volume: int | None = None
        self.muted: bool | None = None
        self.input_volume: int | None = None  # Eingangspegel (PipeWire-Quelle) in %
        self.input_db: float | None = None
        self.sink: dict | None = None
        self.source: dict | None = None
        self.url: str | None = None

        self._module_id: int | None = None
        self._loop_key: tuple[str, str] | None = None
        self._last_module_check = 0.0
        self._ffmpeg: asyncio.subprocess.Process | None = None
        self._ffmpeg_key: tuple[str, str] | None = None
        self._ffmpeg_started = 0.0
        self._ffmpeg_err: deque[str] = deque(maxlen=12)
        self._retry_at = 0.0
        self._last_stream_state: str | None = None
        self._pactl_error: str | None = None

        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        # Live-Meldungen von PipeWire (pactl subscribe): Pegel/Lautstärke sofort nachlesen
        self._sub_task: asyncio.Task | None = None
        self._sub_proc: asyncio.subprocess.Process | None = None
        self._sub_alive = False
        self._need_levels = False
        self._need_discovery = False

    # ------------------------------------------------------------------ #
    # Lebenszyklus
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        try:
            await self._cleanup_loopbacks()
        except MonitorError as exc:
            log.info("Abhören: Aufräumen übersprungen (%s)", exc.message)
        self._task = asyncio.create_task(self._loop(), name="monitor")
        self._sub_task = asyncio.create_task(self._subscribe_loop(), name="monitor-subscribe")

    async def stop(self) -> None:
        tasks = [t for t in (self._task, self._sub_task) if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._stop_ffmpeg()
        try:
            await self._stop_loopback()
        except MonitorError:
            pass

    def poke(self) -> None:
        self._wake.set()

    def notify_stream_state(self, state: str) -> None:
        """Geht der Stream live, sofort (ohne Wartezeit) neu verbinden."""
        if state == "live" and self._last_stream_state != "live" and self.mode == "live":
            self._retry_at = 0.0
            self.poke()
        self._last_stream_state = state

    def _set(self, **changes) -> None:
        changed = False
        for key, value in changes.items():
            if getattr(self, key) != value:
                setattr(self, key, value)
                changed = True
        if changed:
            try:
                self._on_change()
            except Exception:  # pragma: no cover
                log.exception("on_change fehlgeschlagen")

    # ------------------------------------------------------------------ #
    # Öffentliche Befehle
    # ------------------------------------------------------------------ #
    async def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise MonitorError("Unbekannte Abhörquelle", 422)
        self._retry_at = 0.0
        self._set(mode=mode, state="off" if mode == "off" else "starting",
                  detail=None if mode == "off" else "Wird gestartet …")
        self.poke()

    async def set_volume(self, volume: int) -> int:
        sink = self._require_sink()
        volume = max(0, min(100, int(volume)))
        await self._pactl("set-sink-volume", sink, f"{volume}%")
        self._set(volume=volume)
        return volume

    async def set_mute(self, muted: bool) -> None:
        sink = self._require_sink()
        await self._pactl("set-sink-mute", sink, "1" if muted else "0")
        self._set(muted=bool(muted))

    async def set_input_volume(self, volume: int) -> int:
        """Eingangspegel des USB-Eingangs (wirkt auf BUTT, Meter und Abhören)."""
        if not self.source:
            raise MonitorError(self._pactl_error or "Kein Eingang gefunden – USB-Stick angeschlossen?")
        volume = max(0, min(150, int(volume)))
        await self._pactl("set-source-volume", self.source["name"], f"{volume}%")
        vol, db = await self._read_source_volume(self.source)
        self._set(input_volume=vol if vol is not None else volume, input_db=db)
        return volume

    def _require_sink(self) -> str:
        if not self.sink:
            raise MonitorError(self._pactl_error or "Kopfhörerausgang (AUX) nicht gefunden")
        return self.sink["name"]

    def snapshot(self) -> dict:
        return {
            "mode": self.mode,
            "state": self.state,
            "detail": self.detail,
            "volume": self.volume,
            "muted": self.muted,
            "output": self.sink["description"] if self.sink else None,
            "input": self.source["description"] if self.source else None,
            "url": self.url,
            "latency_ms": self.s.monitor_latency_ms,
            "input_volume": self.input_volume,
            "input_db": self.input_db,
        }

    # ------------------------------------------------------------------ #
    # Hilfsprozesse
    # ------------------------------------------------------------------ #
    async def _pactl(self, *args: str, timeout: float = 4.0) -> str:
        try:
            proc = await asyncio.create_subprocess_exec(
                self.s.pactl_bin, *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=self._env,
            )
        except FileNotFoundError as exc:
            raise MonitorError("pactl fehlt – sudo apt install pulseaudio-utils") from exc
        try:
            out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise MonitorError("PipeWire antwortet nicht") from exc
        out = out_b.decode("utf-8", errors="replace")
        if proc.returncode != 0:
            low = out.lower()
            if "connection" in low and ("refused" in low or "failure" in low):
                raise MonitorError("PipeWire nicht erreichbar – läuft die Benutzersitzung (Linger)?")
            first = out.strip().splitlines()[0] if out.strip() else f"Exit-Code {proc.returncode}"
            raise MonitorError(f"pactl: {first[:140]}")
        return out

    async def _list(self, kind: str) -> list[dict]:
        try:
            data = json.loads(await self._pactl("-f", "json", "list", kind))
            return [
                {"name": d.get("name", ""), "description": d.get("description") or d.get("name", "")}
                for d in data
                if d.get("name")
            ]
        except (MonitorError, ValueError) as exc:
            if isinstance(exc, MonitorError) and "PipeWire" in exc.message:
                raise
            # ältere pactl ohne JSON-Ausgabe
            out = await self._pactl("list", "short", kind)
            items = []
            for line in out.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    items.append({"name": parts[1], "description": parts[1]})
            return items

    @staticmethod
    def _match(items: list[dict], want: str) -> dict | None:
        want_l = want.lower()
        for it in items:
            if it["name"] == want:
                return it
        for it in items:
            if want_l in it["name"].lower() or want_l in it["description"].lower():
                return it
        return None

    def _pick_sink(self, sinks: list[dict]) -> dict | None:
        if self.s.monitor_sink:
            return self._match(sinks, self.s.monitor_sink)
        for it in sinks:  # Pi-Kopfhörerbuchse (bcm2835 bzw. "…mailbox…" auf dem Pi 4)
            name = it["name"].lower()
            if "bcm2835" in name or ("mailbox" in name and "hdmi" not in name):
                return it
        for it in sinks:
            d = it["description"].lower()
            if "headphone" in d or "kopfhörer" in d:
                return it
        for it in sinks:
            d = f'{it["name"]} {it["description"]}'.lower()
            if "built-in" in d and "hdmi" not in d and "digital" not in d:
                return it
        return None

    async def _pick_source(self, sources: list[dict]) -> dict | None:
        real = [s for s in sources if not s["name"].endswith(".monitor")]
        if self.s.monitor_source:
            return self._match(real, self.s.monitor_source)
        try:
            default = (await self._pactl("get-default-source")).strip()
        except MonitorError:
            default = ""
        for it in real:
            if it["name"] == default:
                return it
        for it in real:
            if "usb" in it["name"].lower():
                return it
        return real[0] if real else None

    async def _discover(self) -> None:
        try:
            sinks = await self._list("sinks")
            sources = await self._list("sources")
            sink = self._pick_sink(sinks)
            source = await self._pick_source(sources)
            volume = muted = None
            in_volume, in_db = await self._read_source_volume(source)
            if sink:
                vol_out = await self._pactl("get-sink-volume", sink["name"])
                m = re.search(r"(\d+)%", vol_out)
                volume = int(m.group(1)) if m else None
                mute_out = await self._pactl("get-sink-mute", sink["name"])
                muted = "yes" in mute_out.lower()
            self._pactl_error = None
            self._set(sink=sink, source=source, volume=volume, muted=muted,
                      input_volume=in_volume, input_db=in_db)
        except MonitorError as exc:
            self._pactl_error = exc.message
            self._set(sink=None, source=None, volume=None, muted=None, input_volume=None, input_db=None)

    async def _read_source_volume(self, source: dict | None) -> tuple[int | None, float | None]:
        if not source:
            return None, None
        out = await self._pactl("get-source-volume", source["name"])
        m = re.search(r"(\d+)%", out)
        d = re.search(r"(-?inf|-?\d+(?:\.\d+)?) dB", out)
        db = None
        if d:
            db = -120.0 if "inf" in d.group(1) else round(float(d.group(1)), 1)
        return (int(m.group(1)) if m else None), db

    async def _refresh_levels(self) -> None:
        """Nur Pegel/Lautstärke/Stumm der bekannten Geräte neu lesen (nach Live-Meldung)."""
        try:
            in_volume, in_db = await self._read_source_volume(self.source)
            changes: dict = {"input_volume": in_volume, "input_db": in_db}
            if self.sink:
                vol_out = await self._pactl("get-sink-volume", self.sink["name"])
                m = re.search(r"(\d+)%", vol_out)
                changes["volume"] = int(m.group(1)) if m else None
                mute_out = await self._pactl("get-sink-mute", self.sink["name"])
                changes["muted"] = "yes" in mute_out.lower()
            self._set(**changes)
        except MonitorError:
            self._need_discovery = True  # Gerät weg? → beim nächsten Durchlauf alles neu

    async def _subscribe_loop(self) -> None:
        """`pactl subscribe` mitlesen: Änderungen am Eingangspegel (auch per alsamixer,
        wpctl oder BUTT-Einstellungen) und am Kopfhörer kommen sofort in der Oberfläche an."""
        while True:
            try:
                self._sub_proc = await asyncio.create_subprocess_exec(
                    self.s.pactl_bin, "subscribe",
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=self._env,
                )
            except FileNotFoundError:
                return  # pactl fehlt – das meldet bereits die normale Abfrage
            except OSError as exc:
                log.info("pactl subscribe nicht startbar: %s", exc)
                await asyncio.sleep(10)
                continue
            proc = self._sub_proc
            assert proc.stdout is not None
            started = time.monotonic()
            self._sub_alive = True
            try:
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    m = SUBSCRIBE_RE.search(line.decode("utf-8", errors="replace"))
                    if not m:
                        continue
                    event, facility = m.group(1), m.group(2)
                    if facility in ("sink", "source") and event == "change":
                        self._need_levels = True
                    else:  # Gerät neu/entfernt, Standardgerät gewechselt, Karte/Profil
                        self._need_discovery = True
                    self._wake.set()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Fehler beim Mitlesen von pactl subscribe")
            finally:
                self._sub_alive = False
                self._need_discovery = True  # ohne Live-Meldungen wieder regelmäßig abfragen
                self._wake.set()
                if proc.returncode is None:
                    proc.kill()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        pass
                self._sub_proc = None
            # sofort gestorben (z. B. PipeWire noch nicht da) → länger warten
            await asyncio.sleep(3 if time.monotonic() - started > 30 else 10)

    # --- Eingang direkt (Loopback) -----------------------------------------
    async def _cleanup_loopbacks(self) -> None:
        out = await self._pactl("list", "short", "modules")
        for line in out.splitlines():
            if "module-loopback" in line and MARKER in line:
                mod_id = line.split()[0]
                await self._pactl("unload-module", mod_id)
                log.info("Altes Loopback-Modul %s entfernt", mod_id)

    async def _start_loopback(self, source: str, sink: str) -> None:
        out = await self._pactl(
            "load-module", "module-loopback",
            f"source={source}",
            f"sink={sink}",
            f"latency_msec={self.s.monitor_latency_ms}",
            f"source_output_properties=node.name={MARKER}_in",
            f"sink_input_properties=node.name={MARKER}_out",
        )
        try:
            self._module_id = int(out.strip().split()[0])
        except (ValueError, IndexError) as exc:
            raise MonitorError("Loopback konnte nicht gestartet werden") from exc
        self._loop_key = (source, sink)
        self._last_module_check = time.monotonic()
        log.info("Abhören: Eingang direkt (%s → %s), Modul %s", source, sink, self._module_id)

    async def _stop_loopback(self) -> None:
        if self._module_id is not None:
            try:
                await self._pactl("unload-module", str(self._module_id))
            except MonitorError:
                pass
            self._module_id = None
            self._loop_key = None
        await self._cleanup_loopbacks()

    async def _loopback_alive(self) -> bool:
        out = await self._pactl("list", "short", "modules")
        return any(line.split()[0] == str(self._module_id) for line in out.splitlines() if line.split())

    # --- Live-Stream (ffmpeg) ----------------------------------------------
    async def _start_ffmpeg(self, url: str, sink: str) -> None:
        cmd = [
            self.s.ffmpeg_bin, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "4",
            "-probesize", "65536", "-analyzeduration", "500000",
            "-i", url,
            "-vn", "-ac", "2", "-ar", "48000",
            "-f", "pulse", "-device", sink, "-buffer_duration", "250",
            "BUTT Live-Abhören",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env=self._env,
            )
        except FileNotFoundError as exc:
            raise MonitorError("ffmpeg fehlt – sudo apt install ffmpeg") from exc
        self._ffmpeg = proc
        self._ffmpeg_key = (url, sink)
        self._ffmpeg_started = time.monotonic()
        self._ffmpeg_err.clear()
        asyncio.create_task(self._read_stderr(proc), name="ffmpeg-stderr")
        log.info("Abhören: Live-Stream %s → %s", url, sink)

    async def _read_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        try:
            async for raw in proc.stderr:
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    self._ffmpeg_err.append(line)
        finally:
            await proc.wait()
            self.poke()

    async def _stop_ffmpeg(self) -> None:
        proc, self._ffmpeg, self._ffmpeg_key = self._ffmpeg, None, None
        if proc is None or proc.returncode is not None:
            return
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()

    def _explain_ffmpeg_exit(self) -> tuple[str, str]:
        text = " ".join(self._ffmpeg_err).lower()
        if "404" in text or "not found" in text:
            return "waiting", "Stream ist nicht online – warte …"
        if "401" in text or "403" in text:
            return "error", "Server verweigert den Zugriff auf den Stream"
        if "pulse" in text:
            return "error", "Wiedergabe über PipeWire fehlgeschlagen"
        if any(k in text for k in ("connection refused", "timed out", "resolve", "network is unreachable", "no route")):
            return "waiting", "Server nicht erreichbar – neuer Versuch …"
        if "end of file" in text or not text:
            return "waiting", "Stream beendet – neuer Versuch …"
        return "waiting", f"Stream unterbrochen ({self._ffmpeg_err[-1][:80]})"

    # ------------------------------------------------------------------ #
    # Abgleich Soll ↔ Ist
    # ------------------------------------------------------------------ #
    async def _loop(self) -> None:
        next_discovery = 0.0
        while True:
            try:
                async with self._lock:
                    now = time.monotonic()
                    if now >= next_discovery or self._need_discovery:
                        self._need_discovery = self._need_levels = False
                        await self._discover()
                        next_discovery = now + (DISCOVERY_IDLE if self._sub_alive else DISCOVERY_POLL)
                    elif self._need_levels:
                        self._need_levels = False
                        await self._refresh_levels()
                    await self._reconcile()
            except asyncio.CancelledError:
                raise
            except MonitorError as exc:
                self._set(state="error", detail=exc.message)
            except Exception:
                log.exception("Fehler im Abhör-Loop")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            if self._need_levels or self._need_discovery:
                await asyncio.sleep(0.1)  # mehrere Live-Meldungen bündeln
                self._wake.clear()

    async def _reconcile(self) -> None:
        mode = self.mode
        url = self._get_url() if mode == "live" else None
        if mode == "live":
            self._set(url=url)

        if mode != "input" and self._module_id is not None:
            await self._stop_loopback()
        if mode != "live" and self._ffmpeg is not None:
            await self._stop_ffmpeg()

        if mode == "off":
            self._set(state="off", detail=None)
            return
        if not self.sink:
            if self._module_id is not None:
                await self._stop_loopback()
            await self._stop_ffmpeg()
            self._set(state="error", detail=self._pactl_error or "Kopfhörerausgang (AUX) nicht gefunden")
            return

        if mode == "input":
            if not self.source:
                if self._module_id is not None:
                    await self._stop_loopback()
                self._set(state="error", detail="Kein Eingang gefunden – USB-Stick angeschlossen?")
                return
            key = (self.source["name"], self.sink["name"])
            now = time.monotonic()
            if self._module_id is not None and self._loop_key != key:
                await self._stop_loopback()
            if self._module_id is None:
                await self._start_loopback(*key)
            elif now - self._last_module_check > 5.0:
                self._last_module_check = now
                if not await self._loopback_alive():
                    log.warning("Loopback-Modul verschwunden – starte neu")
                    self._module_id = None
                    await self._start_loopback(*key)
            self._set(state="running", detail=f"Eingang direkt · ca. {self.s.monitor_latency_ms} ms")
            return

        # mode == "live"
        if not url:
            await self._stop_ffmpeg()
            self._set(state="error", detail="Keine Stream-Adresse – Server-Profil oder MONITOR_STREAM_URL")
            return
        key = (url, self.sink["name"])
        if self._ffmpeg is not None and self._ffmpeg_key != key:
            await self._stop_ffmpeg()
        proc = self._ffmpeg
        now = time.monotonic()
        if proc is not None and proc.returncode is not None:
            state, detail = self._explain_ffmpeg_exit()
            log.info("Live-Abhören beendet (rc=%s): %s", proc.returncode, " | ".join(self._ffmpeg_err) or "-")
            self._ffmpeg = None
            self._ffmpeg_key = None
            self._retry_at = now + LIVE_RETRY
            self._set(state=state, detail=detail)
            return
        if proc is None:
            if now < self._retry_at:
                return
            await self._start_ffmpeg(*key)
            self._set(state="starting", detail="Verbinde mit dem Live-Stream …")
            return
        if now - self._ffmpeg_started >= LIVE_STABLE_AFTER:
            self._set(state="running", detail="Live-Stream · wie bei den Hörern (verzögert)")
