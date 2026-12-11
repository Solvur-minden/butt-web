"""
Zentrale Konfiguration – ausschließlich über Umgebungsvariablen.

Im Produktivbetrieb werden die Werte über /etc/default/butt-web gesetzt
(siehe deploy/butt-web.env), lokal reicht ein `export VAR=...`.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value is None:
        return default
    value = value.strip()
    return value if value != "" else default


def _env_optional(name: str, default: str) -> str:
    """Wie _env, aber ein explizit leerer Wert deaktiviert die Funktion."""
    value = os.environ.get(name)
    return default if value is None else value.strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name)
    if raw is None:
        return default
    return raw.lower() in {"1", "true", "yes", "on", "ja"}


def _ensure_runtime_dir() -> None:
    """PipeWire/Pulse-Clients (pactl, ffmpeg, sounddevice→pipewire) finden ihre
    Sockets über XDG_RUNTIME_DIR. Als systemd-Dienst fehlt die Variable."""
    if not os.environ.get("XDG_RUNTIME_DIR") and hasattr(os, "getuid"):
        candidate = f"/run/user/{os.getuid()}"
        if os.path.isdir(candidate):
            os.environ["XDG_RUNTIME_DIR"] = candidate


_ensure_runtime_dir()


def _detect_butt_binary() -> str:
    """butt-client bevorzugen (kein FLTK nötig), sonst butt selbst."""
    explicit = _env("BUTT_BIN")
    if explicit:
        return explicit
    for candidate in ("butt-client", "butt"):
        found = shutil.which(candidate)
        if found:
            return found
    return "butt"


@dataclass(frozen=True)
class Settings:
    # --- BUTT Command Server -------------------------------------------------
    butt_bin: str = field(default_factory=_detect_butt_binary)
    butt_host: str = field(default_factory=lambda: _env("BUTT_HOST", "127.0.0.1"))
    butt_port: int = field(default_factory=lambda: _env_int("BUTT_PORT", 1256))
    butt_config: Path = field(
        default_factory=lambda: Path(_env("BUTT_CONFIG", "~/.buttrc")).expanduser()  # type: ignore[arg-type]
    )
    # BUTT beantwortet max. ~1 Status-Anfrage pro Sekunde → nie unter 1.0 s.
    poll_interval: float = field(default_factory=lambda: max(1.0, _env_float("BUTT_POLL_INTERVAL", 1.0)))
    cmd_timeout: float = field(default_factory=lambda: _env_float("BUTT_CMD_TIMEOUT", 4.0))
    connect_timeout: float = field(default_factory=lambda: _env_float("BUTT_CONNECT_TIMEOUT", 20.0))

    # --- systemd-Dienst der Engine ------------------------------------------
    # Leer lassen, wenn BUTT nicht als systemd-Dienst läuft (z. B. Desktop-Autostart).
    butt_service: str = field(default_factory=lambda: _env_optional("BUTT_SERVICE", "butt-engine.service"))
    restart_cmd: str = field(
        default_factory=lambda: _env_optional(
            "BUTT_RESTART_CMD", "sudo -n /usr/bin/systemctl restart butt-engine.service"
        )
    )

    # --- Zweiter Server (zweite BUTT-Instanz, eigener Port) ----------------
    butt2_enabled: bool = field(default_factory=lambda: _env_bool("BUTT2_ENABLED", True))
    butt2_port: int = field(default_factory=lambda: _env_int("BUTT2_PORT", 1257))
    butt2_service: str = field(default_factory=lambda: _env_optional("BUTT2_SERVICE", "butt-engine2.service"))
    butt2_restart_cmd: str = field(
        default_factory=lambda: _env_optional(
            "BUTT2_RESTART_CMD", "sudo -n /usr/bin/systemctl restart butt-engine2.service"
        )
    )
    # Gewählte Server-Profile über Neustarts merken
    state_file: Path = field(
        default_factory=lambda: Path(_env("STATE_FILE", "~/.config/butt-web/state.json")).expanduser()  # type: ignore[arg-type]
    )

    # --- Audio-Meter ---------------------------------------------------------
    # Gerätename (Teilstring reicht, z. B. "studio_capture") oder Index; leer = Standardeingang.
    # "demo" erzeugt ein synthetisches Signal (Entwicklung ohne Hardware).
    audio_device: str | None = field(default_factory=lambda: _env("AUDIO_DEVICE"))
    audio_samplerate: int = field(default_factory=lambda: _env_int("AUDIO_SAMPLERATE", 0))  # 0 = Geräte-Default
    audio_channels: int = field(default_factory=lambda: _env_int("AUDIO_CHANNELS", 2))
    audio_blocksize: int = field(default_factory=lambda: _env_int("AUDIO_BLOCKSIZE", 0))  # 0 = ~50 Blöcke/s
    meter_hz: float = field(default_factory=lambda: min(60.0, max(10.0, _env_float("METER_HZ", 40.0))))
    clip_dbfs: float = field(default_factory=lambda: _env_float("METER_CLIP_DBFS", -0.3))
    # Fällt das Audio-Interface aus, werden BUTTs eigene Pegel (1 Hz) angezeigt.
    meter_butt_fallback: bool = field(default_factory=lambda: _env_bool("METER_BUTT_FALLBACK", True))
    # Meter zeigt den Sendepegel: BUTTs eigene Verstärkung (Gain/Mixer) wird eingerechnet.
    # Name des Senders oben links in der Oberfläche
    station_name: str = field(default_factory=lambda: _env("STATION_NAME", "Segenswelle") or "Segenswelle")
    meter_include_butt_gain: bool = field(default_factory=lambda: _env_bool("METER_INCLUDE_BUTT_GAIN", True))

    # --- Abhören über den Kopfhörerausgang (AUX) ----------------------------
    # PipeWire/Pulse-Namen; leer = automatisch (AUX = bcm2835, Eingang = Standardquelle)
    monitor_sink: str | None = field(default_factory=lambda: _env("MONITOR_SINK"))
    monitor_source: str | None = field(default_factory=lambda: _env("MONITOR_SOURCE"))
    # Leer = aus dem aktiven BUTT-Server-Profil ableiten (http://adresse:port/mount)
    monitor_stream_url: str | None = field(default_factory=lambda: _env("MONITOR_STREAM_URL"))
    monitor_latency_ms: int = field(default_factory=lambda: max(20, _env_int("MONITOR_LATENCY_MS", 60)))
    monitor_default_mode: str = field(default_factory=lambda: _env("MONITOR_DEFAULT_MODE", "off") or "off")
    pactl_bin: str = field(default_factory=lambda: _env("PACTL_BIN", "pactl") or "pactl")
    ffmpeg_bin: str = field(default_factory=lambda: _env("FFMPEG_BIN", "ffmpeg") or "ffmpeg")

    # --- Web-Server ----------------------------------------------------------
    web_host: str = field(default_factory=lambda: _env("WEB_HOST", "0.0.0.0"))
    web_port: int = field(default_factory=lambda: _env_int("WEB_PORT", 8080))
    # Optionaler Zugriffsschutz: UI dann mit http://pi:8080/?token=GEHEIM öffnen.
    web_token: str | None = field(default_factory=lambda: _env("WEB_TOKEN"))
    log_level: str = field(default_factory=lambda: (_env("LOG_LEVEL", "info") or "info").lower())

    frontend_dir: Path = field(
        default_factory=lambda: Path(
            _env("FRONTEND_DIR", str(Path(__file__).resolve().parent.parent / "frontend"))  # type: ignore[arg-type]
        )
    )


settings = Settings()
