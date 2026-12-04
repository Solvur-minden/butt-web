"""
Liest die Server-Profile aus der BUTT-Konfiguration (~/.buttrc).

Format (von BUTT selbst geschrieben, siehe src/cfg.cpp):

    [main]
    server = Segenswelle            ← aktuell ausgewählter Server
    srv_ent = Segenswelle;Backup    ← alle Server-Namen, ';'-getrennt
    ...
    [Segenswelle]
    address = segenswelle.de
    port = 8000
    password = ********
    type = 1                        ← 0 = Shoutcast, 1 = Icecast
    tls = 0
    mount = /live
    usr = source

Passwörter werden bewusst nie nach außen gegeben.
"""

from __future__ import annotations

import configparser
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path

log = logging.getLogger("buttrc")

SERVER_TYPES = {0: "Shoutcast", 1: "Icecast"}


@dataclass
class ServerProfile:
    name: str
    address: str = ""
    port: int | None = None
    type: str = "Unbekannt"
    mount: str | None = None
    user: str | None = None
    tls: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ButtConfig:
    path: str
    servers: list[ServerProfile] = field(default_factory=list)
    selected: str | None = None
    error: str | None = None
    mtime: float | None = None

    def has_server(self, name: str) -> bool:
        return any(s.name == name for s in self.servers)

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "items": [s.to_dict() for s in self.servers],
            "selected": self.selected,
            "error": self.error,
        }


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if value in ("", "(none)"):
        return None
    return value


def load_buttrc(path: Path) -> ButtConfig:
    """Parst die Datei tolerant. Fehler landen in `error`, nie als Exception."""
    cfg = ButtConfig(path=str(path))

    try:
        stat = path.stat()
        cfg.mtime = stat.st_mtime
        raw = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        cfg.error = f"Konfiguration nicht gefunden: {path}"
        return cfg
    except PermissionError:
        cfg.error = f"Keine Leserechte für {path}"
        return cfg
    except OSError as exc:
        cfg.error = f"Konfiguration nicht lesbar: {exc}"
        return cfg

    parser = configparser.ConfigParser(
        interpolation=None,  # Pfade wie rec_%m_%d.mp3 nicht interpretieren
        strict=False,  # doppelte Sektionen/Keys tolerieren
        delimiters=("=",),
        comment_prefixes=("#", ";"),
        inline_comment_prefixes=None,
        empty_lines_in_values=False,
    )
    parser.optionxform = str.lower  # type: ignore[assignment]

    try:
        parser.read_string(raw, source=str(path))
    except configparser.Error as exc:
        cfg.error = f"Konfiguration fehlerhaft: {exc.__class__.__name__}"
        log.warning("buttrc parse error: %s", exc)
        return cfg

    if not parser.has_section("main"):
        cfg.error = "Abschnitt [main] fehlt in der BUTT-Konfiguration"
        return cfg

    main = parser["main"]
    names = [n.strip() for n in (main.get("srv_ent") or "").split(";") if n.strip()]
    cfg.selected = _clean(main.get("server"))

    for name in names:
        if not parser.has_section(name):
            log.warning("buttrc: Server '%s' in srv_ent, aber ohne eigenen Abschnitt", name)
            continue
        sec = parser[name]
        try:
            port = int(sec.get("port", "").strip())
        except ValueError:
            port = None
        try:
            type_id = int(sec.get("type", "-1").strip())
        except ValueError:
            type_id = -1
        cfg.servers.append(
            ServerProfile(
                name=name,
                address=_clean(sec.get("address")) or "",
                port=port,
                type=SERVER_TYPES.get(type_id, "Unbekannt"),
                mount=_clean(sec.get("mount")),
                user=_clean(sec.get("usr")),
                tls=(sec.get("tls", "0").strip() == "1"),
            )
        )

    if cfg.selected and not cfg.has_server(cfg.selected):
        cfg.selected = None
    if cfg.selected is None and cfg.servers:
        cfg.selected = cfg.servers[0].name
    if not cfg.servers and cfg.error is None:
        cfg.error = "Keine Server-Profile in der BUTT-Konfiguration angelegt"
    return cfg


class ButtConfigWatcher:
    """Lädt die Datei neu, sobald sich ihr Änderungszeitpunkt ändert."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.config = load_buttrc(path)

    def refresh(self) -> bool:
        """True, wenn sich die Konfiguration geändert hat."""
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            mtime = None
        if mtime == self.config.mtime and (mtime is not None or self.config.error):
            return False
        new = load_buttrc(self.path)
        changed = new.to_dict() != self.config.to_dict()
        self.config = new
        return changed
