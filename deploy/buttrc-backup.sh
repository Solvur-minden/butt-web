#!/usr/bin/env bash
# =====================================================================
#  Schützt die BUTT-Server-Profile (~/.buttrc).
#
#  BUTT schreibt beim Beenden IMMER seine aktuellen Einstellungen in die
#  Datei zurück. Hat eine Instanz in dem Moment keine Server geladen,
#  sind die Profile weg. Dieses Skript sichert jeden Stand mit Servern
#  und stellt den letzten guten Stand wieder her, wenn die Datei leer ist.
#
#  buttrc-backup.sh backup    Stand sichern (nur wenn Server enthalten)
#  buttrc-backup.sh restore   leere/fehlende Datei aus Sicherung herstellen
#  buttrc-backup.sh list      Sicherungen anzeigen
#
#  Wird von butt-engine.service (vor Start / vor Stopp) und vom Installer
#  aufgerufen. Sicherungen: ~/.buttrc-backup/ (die letzten 20)
# =====================================================================
set -u

BUTTRC="${BUTTRC:-$HOME/.buttrc}"
DIR="${BUTTRC_BACKUP_DIR:-$HOME/.buttrc-backup}"
KEEP=20

has_servers() {
  [ -f "$1" ] && grep -qE '^[[:space:]]*srv_ent[[:space:]]*=[[:space:]]*[^[:space:];]' "$1"
}

latest() {
  ls -1t "$DIR"/buttrc-* 2>/dev/null | head -1
}

do_backup() {
  has_servers "$BUTTRC" || return 0
  mkdir -p "$DIR"
  chmod 700 "$DIR" 2>/dev/null || true
  local last
  last="$(latest)"
  if [ -z "$last" ] || ! cmp -s "$BUTTRC" "$last"; then
    cp -p "$BUTTRC" "$DIR/buttrc-$(date +%Y%m%d-%H%M%S)"
    echo "buttrc-backup: Stand gesichert"
  fi
  ls -1t "$DIR"/buttrc-* 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -f
}

do_restore() {
  has_servers "$BUTTRC" && return 0
  local src
  src="$(latest)"
  if [ -z "$src" ]; then
    # ältere Sicherungen des Installers berücksichtigen
    # Namen enthalten das Datum → alphabetisch = zeitlich; der letzte gute Treffer gewinnt
    for f in "$BUTTRC".alt-*; do
      if has_servers "$f"; then src="$f"; fi
    done
  fi
  if [ -n "$src" ] && has_servers "$src"; then
    cp -p "$src" "$BUTTRC"
    echo "buttrc-backup: Server-Profile fehlten – wiederhergestellt aus $src"
    return 0
  fi
  echo "buttrc-backup: keine Server-Profile und keine Sicherung vorhanden" >&2
  return 1
}

case "${1:-backup}" in
  backup) do_backup ;;
  restore) do_restore ;;
  list) ls -1t "$DIR"/buttrc-* 2>/dev/null || echo "keine Sicherungen" ;;
  *) echo "Aufruf: $0 backup|restore|list" >&2; exit 2 ;;
esac
