#!/usr/bin/env bash
# =====================================================================
#  Öffnet die BUTT-Oberfläche im Vollbild auf dem Pi-Display.
#  Wird beim Anmelden am Desktop über ~/.config/autostart gestartet
#  (vom Installer eingerichtet). Schließt man das Fenster bewusst,
#  bleibt es zu; stürzt der Browser ab, öffnet er sich neu.
# =====================================================================
set -u

ENV_FILE=/etc/default/butt-web
PORT=8080
TOKEN=""
if [ -r "$ENV_FILE" ]; then
  P="$(sed -nE 's/^WEB_PORT="?([0-9]+)"?.*/\1/p' "$ENV_FILE" | tail -1)"
  PORT="${P:-8080}"
  TOKEN="$(sed -nE 's/^WEB_TOKEN="?([^"]*)"?.*/\1/p' "$ENV_FILE" | tail -1)"
fi
URL="http://localhost:${PORT}/?kiosk=1${TOKEN:+&token=$TOKEN}"

BROWSER="$(command -v chromium || command -v chromium-browser || true)"
if [ -z "$BROWSER" ]; then
  echo "butt-web-kiosk: Chromium nicht gefunden" >&2
  exit 1
fi

# Auf die Oberfläche warten (Dienste starten beim Booten parallel)
for _ in $(seq 1 90); do
  curl -fs -m 2 -o /dev/null "http://localhost:${PORT}/" && break
  sleep 1
done

# Eigenes Profil: stört keinen normalen Browser, keine Wiederherstellen-Leiste
PROFILE="$HOME/.config/butt-web-kiosk"
mkdir -p "$PROFILE"

for _ in $(seq 1 20); do
  sed -i 's/"exited_cleanly":false/"exited_cleanly":true/; s/"exit_type":"[^"]*"/"exit_type":"Normal"/' \
    "$PROFILE/Default/Preferences" 2>/dev/null || true
  "$BROWSER" \
    --kiosk \
    --user-data-dir="$PROFILE" \
    --noerrdialogs \
    --disable-infobars \
    --no-first-run \
    --disable-session-crashed-bubble \
    --disable-features=Translate,TranslateUI \
    --password-store=basic \
    --check-for-update-interval=31536000 \
    --overscroll-history-navigation=0 \
    --disable-pinch \
    "$URL" >/dev/null 2>&1
  rc=$?
  [ "$rc" -eq 0 ] && break   # bewusst geschlossen
  sleep 3                    # Absturz → neu öffnen
done
