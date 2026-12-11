"""
Nicht-blockierendes Pegel-Metering (L/R, dBFS) über PortAudio/sounddevice.

* Läuft in einem eigenen Supervisor-Thread; der Audio-Callback akkumuliert
  nur Peak und Quadratsumme (kein Python-Overhead im Event-Loop).
* `read()` wird vom asyncio-Broadcaster mit METER_HZ aufgerufen und liefert
  Peak/RMS seit dem letzten Aufruf → keine Spitze geht verloren.
* Fällt das Interface weg (USB gezogen, xrun-Kaskade, BUTT blockiert das
  Gerät …), schließt der Supervisor den Stream, scannt die Geräte neu und
  versucht es mit Backoff erneut. Die Web-App läuft in jedem Fall weiter.

WICHTIG: BUTT und dieses Meter lesen dasselbe Eingangssignal. Ein rohes
ALSA-hw-Gerät kann nur EIN Prozess öffnen → `dsnoop` verwenden
(siehe deploy/asound.conf) oder PipeWire/PulseAudio.
"""

from __future__ import annotations

import logging
import math
import random
import threading
import time
from typing import Any

from settings import Settings

log = logging.getLogger("meter")

FLOOR_DB = -90.0


def _to_db(x: float) -> float:
    if x <= 1e-9:
        return FLOOR_DB
    return max(FLOOR_DB, 20.0 * math.log10(x))


class AudioMeter:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self._demo = (settings.audio_device or "").lower() == "demo"
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._np: Any = None
        self._sd: Any = None

        # Akkumulatoren (vom Audio-Thread befüllt)
        self._channels = 2
        self._acc_peak: Any = None
        self._acc_ss: Any = None
        self._acc_n = 0
        self._last_cb = 0.0
        self._xruns = 0

        # Status fürs UI; status_version erhöht sich bei jeder Änderung
        self._status: dict = {
            "source": "demo" if self._demo else "device",
            "state": "starting",
            "device": "Demo-Signal" if self._demo else (settings.audio_device or "Standard-Eingang"),
            "samplerate": None,
            "channels": None,
            "error": None,
        }
        self.status_version = 0
        self._last_logged_error: str | None = None

    # ------------------------------------------------------------------ #
    @property
    def status(self) -> dict:
        with self._lock:
            return dict(self._status, xruns=self._xruns)

    @property
    def running(self) -> bool:
        return self._status["state"] == "running"

    def _set_status(self, **changes: Any) -> None:
        with self._lock:
            new = {**self._status, **changes}
            if new != self._status:
                self._status = new
                self.status_version += 1

    # ------------------------------------------------------------------ #
    def start(self) -> None:
        if self._demo:
            self._set_status(state="running", samplerate=48000, channels=2)
            return
        self._thread = threading.Thread(target=self._supervise, name="audio-meter", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3.0)

    # ------------------------------------------------------------------ #
    # Supervisor
    # ------------------------------------------------------------------ #
    def _import_backend(self) -> bool:
        if self._sd is not None:
            return True
        try:
            import numpy as np  # noqa: WPS433
            import sounddevice as sd  # noqa: WPS433
        except (ImportError, OSError) as exc:
            # OSError: libportaudio2 fehlt
            self._fail(f"PortAudio/sounddevice nicht verfügbar: {exc}", state="unavailable")
            return False
        self._np, self._sd = np, sd
        return True

    def _fail(self, message: str, state: str = "error") -> None:
        self._set_status(state=state, error=message)
        if message != self._last_logged_error:
            log.warning("Audio-Meter: %s", message)
            self._last_logged_error = message

    def _supervise(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            if not self._import_backend():
                self._stop.wait(15.0)
                continue
            try:
                self._run_stream()
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001 – alles abfangen, Thread muss leben
                self._fail(str(exc) or exc.__class__.__name__)
            if self._stop.is_set():
                break
            self._stop.wait(backoff)
            backoff = min(backoff * 2.0, 10.0)
            self._rescan_devices()
        self._set_status(state="stopped")

    def _rescan_devices(self) -> None:
        """PortAudio cached die Geräteliste – nach Abstecken neu initialisieren."""
        sd = self._sd
        try:
            sd._terminate()  # noqa: SLF001 – offizielle Empfehlung für Hotplug
            sd._initialize()  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            log.debug("PortAudio-Rescan fehlgeschlagen: %s", exc)

    def _resolve_device(self) -> tuple[int, dict]:
        sd = self._sd
        want = self.s.audio_device
        devices = sd.query_devices()
        if want is None:
            idx = sd.default.device[0]
            if idx is None or idx < 0:
                raise RuntimeError("Kein Standard-Eingabegerät gefunden")
            info = sd.query_devices(idx)
            if info["max_input_channels"] < 1:
                raise RuntimeError(f"Standardgerät „{info['name']}“ hat keine Eingänge")
            return int(idx), info
        if want.isdigit():
            idx = int(want)
            if idx >= len(devices):
                raise RuntimeError(f"Audio-Gerät #{idx} nicht vorhanden")
            info = devices[idx]
            if info["max_input_channels"] < 1:
                raise RuntimeError(f"Audio-Gerät #{idx} hat keine Eingänge")
            return idx, info
        candidates = [
            (i, d) for i, d in enumerate(devices)
            if d["max_input_channels"] > 0 and want.lower() in d["name"].lower()
        ]
        if not candidates:
            raise RuntimeError(f"Audio-Gerät „{want}“ nicht gefunden (getrennt?)")
        exact = [c for c in candidates if c[1]["name"].lower() == want.lower()]
        return (exact or candidates)[0]

    def _run_stream(self) -> None:
        sd, np = self._sd, self._np
        self._set_status(state="opening", error=None)
        idx, info = self._resolve_device()
        channels = max(1, min(self.s.audio_channels, int(info["max_input_channels"])))
        samplerate = self.s.audio_samplerate or int(info["default_samplerate"] or 48000)
        # ~20 ms Blöcke (50/s) reichen für 40 Hz Anzeige und belasten PipeWire nicht
        blocksize = self.s.audio_blocksize or max(256, int(samplerate / 50))

        with self._lock:
            self._channels = channels
            self._acc_peak = np.zeros(channels, dtype=np.float32)
            self._acc_ss = np.zeros(channels, dtype=np.float64)
            self._acc_n = 0

        stream = sd.InputStream(
            device=idx,
            channels=channels,
            samplerate=samplerate,
            blocksize=blocksize,
            dtype="float32",
            latency=0.08,
            callback=self._callback,
        )
        try:
            stream.start()
            self._last_cb = time.monotonic()
            self._set_status(
                state="running",
                device=info["name"],
                samplerate=samplerate,
                channels=channels,
                error=None,
            )
            self._last_logged_error = None
            log.info("Audio-Meter aktiv: %s, %d Hz, %d ch", info["name"], samplerate, channels)

            while not self._stop.is_set():
                self._stop.wait(0.25)
                if not stream.active:
                    raise RuntimeError("Audio-Stream wurde beendet")
                if time.monotonic() - self._last_cb > 2.0:
                    raise RuntimeError("Keine Audiodaten mehr – Interface getrennt?")
        finally:
            self._close_stream(stream)

    def _close_stream(self, stream: Any) -> None:
        """Schließen kann bei abgezogenem USB-Gerät hängen → mit Timeout."""

        def _close() -> None:
            try:
                stream.abort(ignore_errors=True)
                stream.close(ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass

        t = threading.Thread(target=_close, name="audio-close", daemon=True)
        t.start()
        t.join(timeout=2.0)
        if t.is_alive():
            log.warning("Audio-Stream ließ sich nicht sauber schließen (ignoriert)")

    # ------------------------------------------------------------------ #
    # Audio-Callback (PortAudio-Thread) – so schlank wie möglich
    # ------------------------------------------------------------------ #
    def _callback(self, indata: Any, frames: int, time_info: Any, status: Any) -> None:  # noqa: ARG002
        np = self._np
        peak = np.abs(indata).max(axis=0)
        ss = np.einsum("ij,ij->j", indata, indata, dtype=np.float64)
        with self._lock:
            if status:
                self._xruns += 1
            if self._acc_peak is None or self._acc_peak.shape != peak.shape:
                return
            np.maximum(self._acc_peak, peak, out=self._acc_peak)
            self._acc_ss += ss
            self._acc_n += frames
            self._last_cb = time.monotonic()

    # ------------------------------------------------------------------ #
    # Abfrage aus dem Event-Loop
    # ------------------------------------------------------------------ #
    def read(self, gain_db: float = 0.0) -> dict | None:
        """Peak/RMS seit dem letzten Aufruf als dBFS; None = keine neuen Daten.

        gain_db: Verstärkung, die danach noch auf das Signal kommt (BUTT-Gain).
        Das Meter zeigt dann den Sendepegel; die Clip-LED leuchtet, wenn der
        Eingang selbst ODER das verstärkte Signal übersteuert.
        """
        if self._demo:
            return self._demo_frame()
        with self._lock:
            if self._acc_n == 0 or self._acc_peak is None:
                return None
            peak = [float(v) for v in self._acc_peak]
            rms = [math.sqrt(float(v) / self._acc_n) for v in self._acc_ss]
            self._acc_peak[:] = 0.0
            self._acc_ss[:] = 0.0
            self._acc_n = 0
        if len(peak) == 1:
            peak, rms = peak * 2, rms * 2
        peak_db = [_to_db(peak[0]), _to_db(peak[1])]
        rms_db = [_to_db(rms[0]), _to_db(rms[1])]
        if not gain_db:
            return self.frame(peak_db, rms_db)
        def amp(v: float) -> float:
            return v if v <= FLOOR_DB else max(FLOOR_DB, v + gain_db)

        frame = self.frame([amp(v) for v in peak_db], [amp(v) for v in rms_db])
        clip = self.s.clip_dbfs
        frame["c"] = [int(frame["c"][i] or peak_db[i] >= clip) for i in (0, 1)]
        return frame

    def frame(self, peak_db: list[float], rms_db: list[float]) -> dict:
        clip = self.s.clip_dbfs
        return {
            "p": [round(peak_db[0], 1), round(peak_db[1], 1)],
            "r": [round(rms_db[0], 1), round(rms_db[1], 1)],
            "c": [int(peak_db[0] >= clip), int(peak_db[1] >= clip)],
        }

    # ------------------------------------------------------------------ #
    def _demo_frame(self) -> dict:
        t = time.monotonic()
        phrase = 0.5 + 0.5 * math.sin(t * 0.37)  # langsame "Dynamik"
        beat = max(0.0, math.sin(t * 2 * math.pi * 1.9)) ** 6  # Kick-artige Spitzen
        base = -30 + 14 * phrase + 9 * beat
        out_p, out_r = [], []
        for ch in (0, 1):
            jitter = random.gauss(0, 1.6) + (0.8 if ch else 0.0)
            peak = base + jitter + random.random() * 4
            if random.random() < 0.0025:
                peak = 0.0  # gelegentliches Clipping zur Demonstration
            out_p.append(min(0.0, peak))
            out_r.append(min(0.0, peak - 9 - random.random() * 2))
        return self.frame(out_p, out_r)
