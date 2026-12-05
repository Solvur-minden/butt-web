#!/usr/bin/env bash
# =====================================================================
#  BUTT mit Oberfläche auf dem Pi-Display öffnen (Einstellungen,
#  Server-Profile, Audio-Gerät, Konfiguration importieren …).
#
#  Aufruf (per SSH oder am Pi):   bash /opt/butt-web/tools/butt-settings.sh
#
#  Ablauf: Hintergrunddienst anhalten → Vollbild schließen → BUTT öffnen.
#  Sobald du BUTT schließt, läuft wieder alles automatisch wie vorher.
# =====================================================================
set -u
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
APP_DIR="${BUTT_WEB_DIR:-/opt/butt-web}"
BUTTRC="$HOME/.buttrc"
BACKUP="$APP_DIR/deploy/buttrc-backup.sh"

B=$'\e[1m'; G=$'\e[32m'; Y=$'\e[33m'; N=$'\e[0m'
say() { printf '%s==>%s %s\n' "$B" "$N" "$*"; }

# Bildschirm des Pi ansprechen (auch wenn per SSH gestartet)
export DISPLAY="${DISPLAY:-:0}"
if [ -z "${WAYLAND_DISPLAY:-}" ]; then
  for s in "$XDG_RUNTIME_DIR"/wayland-*; do
    if [ -S "$s" ]; then export WAYLAND_DISPLAY="${s##*/}"; break; fi
  done
fi

restore() {
  say "BUTT geschlossen – Hintergrunddienst übernimmt wieder"
  "$BACKUP" backup >/dev/null 2>&1 || true
  sudo -n systemctl start butt-engine.service 2>/dev/null || sudo systemctl start butt-engine.service
  # Server 2 übernimmt die geänderten Profile beim Neustart
  if systemctl is-enabled -q butt-engine2.service 2>/dev/null; then
    sudo -n systemctl restart butt-engine2.service 2>/dev/null || sudo systemctl restart butt-engine2.service
  fi
  if [ -x "$APP_DIR/deploy/kiosk.sh" ] && [ -f "$HOME/.config/autostart/butt-web-kiosk.desktop" ]; then
    nohup "$APP_DIR/deploy/kiosk.sh" >/dev/null 2>&1 &
    disown || true
    say "Vollbild wird wieder geöffnet"
  fi
  printf '%s  ✓ Fertig%s\n' "$G" "$N"
}

say "Hintergrunddienst anhalten"
"$BACKUP" backup >/dev/null 2>&1 || true
sudo -n systemctl stop butt-engine.service 2>/dev/null || sudo systemctl stop butt-engine.service
if pgrep -x butt >/dev/null; then
  pkill -x butt
  sleep 1
fi

say "Vollbild schließen"
pkill -f 'deploy/kiosk.sh' 2>/dev/null || true
pkill -f 'butt-web-kiosk' 2>/dev/null || true
sleep 1

trap restore EXIT
say "BUTT öffnet sich jetzt auf dem Pi-Display"
printf '    %sEinstellungen ändern → „Save“ drücken → BUTT schließen.%s\n' "$Y" "$N"
printf '    Dieses Fenster offen lassen, bis BUTT geschlossen ist.\n'
butt -c "$BUTTRC" -p 1256 >/dev/null 2>&1
