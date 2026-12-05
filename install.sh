#!/usr/bin/env bash
# =====================================================================
#  BUTT Web Control – Installer & Updater für Raspberry Pi OS
#
#  Erstinstallation UND Update mit demselben Befehl (als normaler Benutzer):
#    curl -fsSL https://raw.githubusercontent.com/Solvur-minden/butt-web/main/install.sh | bash
#  oder nach der ersten Installation einfach:
#    bash /opt/butt-web/install.sh
#
#  Was passiert:
#    1. Pakete (BUTT, Xvfb, ffmpeg, PipeWire-Werkzeuge, Python)
#    2. Programm nach /opt/butt-web (Git) + Python-Umgebung
#    3. Audio: PipeWire-Sitzung dauerhaft, USB-Stick-Blockade lösen
#    4. BUTT-Konfiguration prüfen bzw. Server-Profil abfragen
#    5. systemd-Dienste butt-engine + butt-web einrichten und starten
#    6. Oberfläche beim Hochfahren im Vollbild auf dem Pi-Display öffnen
#       (abschaltbar mit BUTT_WEB_KIOSK=0)
# =====================================================================
set -euo pipefail

REPO_URL="${BUTT_WEB_REPO:-https://github.com/Solvur-minden/butt-web.git}"
BRANCH="${BUTT_WEB_BRANCH:-main}"
APP_DIR="${BUTT_WEB_DIR:-/opt/butt-web}"

B=$'\e[1m'; G=$'\e[32m'; Y=$'\e[33m'; R=$'\e[31m'; D=$'\e[2m'; N=$'\e[0m'
step() { printf '\n%s==> %s%s\n' "$B" "$*" "$N"; }
ok()   { printf '%s  ✓%s %s\n' "$G" "$N" "$*"; }
warn() { printf '%s  !%s %s\n' "$Y" "$N" "$*"; WARNINGS+=("$*"); }
die()  { printf '\n%s  ✗ %s%s\n\n' "$R" "$*" "$N" >&2; exit 1; }
has_tty() { (exec </dev/tty) 2>/dev/null; }
ask() { # ask VAR "Frage" "Vorschlag"
  local __var=$1 __prompt=$2 __def=$3 __ans=""
  read -rp "    $__prompt [$__def]: " __ans </dev/tty || true
  printf -v "$__var" '%s' "${__ans:-$__def}"
}
yes_no() { # yes_no "Frage" → 0 bei Ja (Standard: Ja)
  local __ans=""
  read -rp "    $1 [J/n]: " __ans </dev/tty || true
  [[ ! "$__ans" =~ ^[nN] ]]
}

WARNINGS=()
NEED_REBOOT=0

# Alles in main(): Bash liest so das komplette Skript ein, bevor es startet –
# wichtig bei "curl … | bash", damit kein Befehl Teile des Skripts von stdin schluckt.
main() {

# --------------------------------------------------------------------- #
[ "$(id -u)" -ne 0 ] || die "Bitte als normaler Benutzer starten (ohne sudo) – sudo wird intern verwendet."
command -v apt-get >/dev/null || die "Dieses Skript ist für Raspberry Pi OS / Debian gedacht."
RUN_USER="$(id -un)"
RUN_UID="$(id -u)"
RUN_HOME="$HOME"
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$RUN_UID}"

printf '%sBUTT Web Control – Installation für %s%s\n' "$B" "$RUN_USER" "$N"
sudo -v || die "sudo-Rechte erforderlich"

# --------------------------------------------------------------------- #
step "1/6  Pakete installieren"
if [ "${BUTT_WEB_REEXEC:-0}" = "1" ]; then
  ok "Bereits erledigt"
else
  sudo apt-get update -qq
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
    git curl butt xvfb python3-venv libportaudio2 ffmpeg pulseaudio-utils alsa-utils >/dev/null
  ok "BUTT, Xvfb, ffmpeg, pactl, Python"
fi

# --------------------------------------------------------------------- #
step "2/6  Programm herunterladen"
if [ "${BUTT_WEB_REEXEC:-0}" = "1" ]; then
  ok "Aktuelle Version: $(git -C "$APP_DIR" log -1 --format='%h – %s')"
elif [ -d "$APP_DIR/.git" ]; then
  OLD_REV="$(git -C "$APP_DIR" rev-parse HEAD 2>/dev/null || true)"
  GIT_TERMINAL_PROMPT=0 git -C "$APP_DIR" fetch -q --depth 1 origin "$BRANCH" \
    || die "Update fehlgeschlagen – ist $REPO_URL erreichbar (öffentlich)?"
  git -C "$APP_DIR" reset -q --hard "origin/$BRANCH"
  ok "Aktualisiert auf $(git -C "$APP_DIR" log -1 --format='%h – %s')"
  # Hat sich der Installer selbst geändert, sofort mit der neuen Fassung weitermachen –
  # sonst liefen neue Schritte (z. B. neue Dienste) erst beim nächsten Update.
  if [ -n "$OLD_REV" ] && ! git -C "$APP_DIR" diff --quiet "$OLD_REV" HEAD -- install.sh 2>/dev/null; then
    ok "Installer wurde aktualisiert – starte die neue Version"
    export BUTT_WEB_REEXEC=1
    exec bash "$APP_DIR/install.sh" "$@"
  fi
else
  if [ -e "$APP_DIR" ]; then
    BACKUP="$APP_DIR.alt-$(date +%Y%m%d-%H%M%S)"
    sudo mv "$APP_DIR" "$BACKUP"
    warn "Alte Installation verschoben nach $BACKUP"
  fi
  sudo mkdir -p "$APP_DIR"
  sudo chown "$RUN_USER": "$APP_DIR"
  GIT_TERMINAL_PROMPT=0 git clone -q --depth 1 -b "$BRANCH" "$REPO_URL" "$APP_DIR" \
    || die "Download fehlgeschlagen – ist das GitHub-Repo öffentlich?"
  ok "Installiert nach $APP_DIR"
fi

[ -x "$APP_DIR/venv/bin/python" ] || python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --disable-pip-version-check -r "$APP_DIR/requirements.txt"
ok "Python-Umgebung bereit"

# --------------------------------------------------------------------- #
step "3/6  Audio einrichten"
sudo loginctl enable-linger "$RUN_USER"
ok "PipeWire läuft auch ohne Desktop-Anmeldung"

# PipeWire nie mit Mini-Puffern laufen lassen (sonst Aussetzer im Stream auf dem Pi 4)
PW_CONF_DIR="$RUN_HOME/.config/pipewire/pipewire.conf.d"
PW_CONF="$PW_CONF_DIR/50-butt-web.conf"
PW_WANT='# Angelegt von butt-web/install.sh – stabile Puffer für Streaming auf dem Pi
context.properties = {
    default.clock.rate        = 48000
    default.clock.quantum     = 1024
    default.clock.min-quantum = 1024
}'
if [ "$(cat "$PW_CONF" 2>/dev/null || true)" != "$PW_WANT" ]; then
  mkdir -p "$PW_CONF_DIR"
  printf '%s\n' "$PW_WANT" > "$PW_CONF"
  systemctl --user restart pipewire.service pipewire-pulse.service wireplumber.service 2>/dev/null || true
  sleep 2
  ok "PipeWire auf stabile Puffer (21 ms) eingestellt"
else
  ok "PipeWire-Puffer bereits eingestellt"
fi

# Pi-Kopfhörerbuchse (bcm2835 / "mailbox"): Der Treiber braucht große Puffer,
# sonst gibt es mit PipeWire kurze Aussetzer und Knackser. Außerdem nie in den
# Ruhezustand schalten (verschluckt sonst den Anfang).
WP_CHANGED=0
WP05_DIR="$RUN_HOME/.config/wireplumber/wireplumber.conf.d"
WP05_FILE="$WP05_DIR/50-butt-web-aux.conf"
WP05_WANT='# Angelegt von butt-web/install.sh – stabile Kopfhörerbuchse am Pi
monitor.alsa.rules = [
  {
    matches = [
      { node.name = "~alsa_output.*mailbox.*" }
      { node.name = "~alsa_output.*bcm2835.*" }
    ]
    actions = {
      update-props = {
        api.alsa.period-size = 1024
        api.alsa.headroom = 8192
        session.suspend-timeout-seconds = 0
      }
    }
  }
]'
WP04_DIR="$RUN_HOME/.config/wireplumber/main.lua.d"
WP04_FILE="$WP04_DIR/51-butt-web-aux.lua"
WP04_WANT='-- Angelegt von butt-web/install.sh – stabile Kopfhörerbuchse am Pi (WirePlumber 0.4)
table.insert(alsa_monitor.rules, {
  matches = {
    { { "node.name", "matches", "alsa_output.*mailbox*" } },
    { { "node.name", "matches", "alsa_output.*bcm2835*" } },
  },
  apply_properties = {
    ["api.alsa.period-size"] = 1024,
    ["api.alsa.headroom"] = 8192,
    ["session.suspend-timeout-seconds"] = 0,
  },
})'
if [ "$(cat "$WP05_FILE" 2>/dev/null || true)" != "$WP05_WANT" ]; then
  mkdir -p "$WP05_DIR"; printf '%s\n' "$WP05_WANT" > "$WP05_FILE"; WP_CHANGED=1
fi
if [ "$(cat "$WP04_FILE" 2>/dev/null || true)" != "$WP04_WANT" ]; then
  mkdir -p "$WP04_DIR"; printf '%s\n' "$WP04_WANT" > "$WP04_FILE"; WP_CHANGED=1
fi
if [ "$WP_CHANGED" -eq 1 ]; then
  systemctl --user restart wireplumber.service pipewire.service pipewire-pulse.service 2>/dev/null || true
  sleep 3
  ok "Kopfhörerbuchse auf große Puffer eingestellt (gegen Aussetzer)"
else
  ok "Kopfhörerbuchse bereits eingestellt"
fi

# BUTT öffnet sonst alle 64 Kanäle des PipeWire-Geräts → halbe CPU-Zeit pro Takt,
# Aussetzer im Stream. Regel gilt nur für das Programm "butt".
PW_CLIENT_RULE='# Angelegt von butt-web/install.sh
# BUTT auf 2 Kanäle begrenzen (sonst 64 Kanäle → Aussetzer auf dem Pi)
alsa.rules = [
    {   matches = [ { application.process.binary = "butt" } ]
        actions = {
            update-props = {
                alsa.channels = { min = 1 max = 2 }
            }
        }
    }
]'
for d in client.conf.d client-rt.conf.d; do
  mkdir -p "$RUN_HOME/.config/pipewire/$d"
  printf '%s\n' "$PW_CLIENT_RULE" > "$RUN_HOME/.config/pipewire/$d/50-butt-web-butt.conf"
done
ok "BUTT nutzt nur noch 2 Kanäle (statt 64)"

# USB-Audio war bei manchen Installationen fest auf Kartenplatz 0 gelegt → Stick fällt aus
USB_PIN_FILES=$(grep -rlsE '^[[:space:]]*options[[:space:]]+snd[-_]usb[-_]audio.*index=0' /etc/modprobe.d/ || true)
if [ -n "$USB_PIN_FILES" ]; then
  for f in $USB_PIN_FILES; do
    sudo sed -i -E 's/^([[:space:]]*options[[:space:]]+snd[-_]usb[-_]audio.*index=0.*)$/# \1   # deaktiviert von butt-web/' "$f"
  done
  warn "USB-Audio war auf Kartenplatz 0 festgelegt – Eintrag deaktiviert ($USB_PIN_FILES)"
  if sudo modprobe -r snd-usb-audio 2>/dev/null && sudo modprobe snd-usb-audio 2>/dev/null; then
    sleep 3
    ok "USB-Audio-Treiber neu geladen"
  else
    NEED_REBOOT=1
  fi
fi

if arecord -l 2>/dev/null | grep -qi "usb"; then
  ok "USB-Eingang erkannt: $(arecord -l 2>/dev/null | grep -i usb | head -1 | sed -E 's/.*: ([^[]+)\[.*/\1/' | xargs)"
elif [ "$NEED_REBOOT" -eq 0 ]; then
  warn "Kein USB-Eingang erkannt – ist der USB-Stick angeschlossen?"
fi

# Automatische Pegelregelung (AGC) günstiger USB-Sticks verstärkt Stille zu Rauschen
AGC_DONE=0
for card in $(arecord -l 2>/dev/null | grep -i usb | sed -nE 's/^card ([0-9]+):.*/\1/p' | sort -u); do
  if amixer -c "$card" sget 'Auto Gain Control' >/dev/null 2>&1; then
    amixer -c "$card" -q sset 'Auto Gain Control' off && AGC_DONE=1
  fi
done
if [ "$AGC_DONE" -eq 1 ]; then
  sudo alsactl store >/dev/null 2>&1 || true
  ok "Automatische Pegelregelung des USB-Sticks ausgeschaltet"
fi

if pactl info >/dev/null 2>&1; then
  if pactl list short sinks 2>/dev/null | awk '{print $2}' | grep -iE 'bcm2835|mailbox|headphone|analog|stereo-fallback' | grep -viq hdmi; then
    ok "Kopfhörerbuchse (AUX) gefunden"
  else
    warn "Kopfhörerbuchse (AUX) nicht in PipeWire gefunden – Abhören evtl. nicht möglich"
  fi
else
  warn "PipeWire antwortet noch nicht – nach einem Neustart erneut prüfen"
fi

# --------------------------------------------------------------------- #
step "4/6  BUTT-Konfiguration"
BUTTRC="$RUN_HOME/.buttrc"
BACKUP_TOOL="$APP_DIR/deploy/buttrc-backup.sh"
chmod +x "$BACKUP_TOOL"
buttrc_has_servers() {
  [ -f "$1" ] && grep -qE '^[[:space:]]*srv_ent[[:space:]]*=[[:space:]]*[^[:space:];]' "$1"
}

# BUTT schreibt beim Beenden seine Einstellungen in die Datei zurück.
# Darum: erst sichern, dann ALLE BUTT-Instanzen beenden, erst danach ändern.
"$BACKUP_TOOL" backup >/dev/null
for unit in butt-engine.service butt-engine2.service; do
  if systemctl is-active -q "$unit"; then
    sudo systemctl stop "$unit"
  fi
done
if pgrep -x butt >/dev/null; then
  if ! has_tty || yes_no "BUTT läuft noch (z. B. am Desktop). Beenden, damit der Dienst übernimmt?"; then
    butt -a 127.0.0.1 -p 1256 -q >/dev/null 2>&1 || true
    sleep 2
    pkill -x butt 2>/dev/null || true
    sleep 1
    ok "Laufendes BUTT beendet"
  else
    warn "Laufendes BUTT nicht beendet – es kann beim Beenden die Server-Profile überschreiben"
  fi
fi
if ! buttrc_has_servers "$BUTTRC" && "$BACKUP_TOOL" restore >/dev/null 2>&1; then
  ok "Server-Profile fehlten – aus der Sicherung wiederhergestellt"
fi

if buttrc_has_servers "$BUTTRC"; then
  ok "Vorhanden: $BUTTRC ($(grep -E '^[[:space:]]*srv_ent' "$BUTTRC" | head -1 | cut -d= -f2- | xargs))"
  # Update-Dialoge würden BUTT im Hintergrund blockieren
  if grep -qE '^[[:space:]]*check_for_update[[:space:]]*=[[:space:]]*1' "$BUTTRC"; then
    sed -i -E 's/^([[:space:]]*check_for_update[[:space:]]*=).*/\1 0/' "$BUTTRC"
    ok "Update-Prüfung in BUTT deaktiviert"
  fi
elif has_tty; then
  echo "    In BUTT ist noch kein Server eingerichtet. Bitte Zugangsdaten eingeben"
  echo "    ${D}(Enter übernimmt den Vorschlag in Klammern)${N}"
  ask SRV_NAME "Profilname" "kutenh"
  ask SRV_ADDR "Server-Adresse" "server1.segenswelle.de"
  ask SRV_PORT "Port" "8080"
  ask SRV_MOUNT "Mountpoint" "/mgmk"
  ask SRV_USER "Benutzer" "source"
  SRV_PASS=""
  while [ -z "$SRV_PASS" ]; do
    read -rsp "    Passwort: " SRV_PASS </dev/tty || true
    echo
  done
  SRV_NAME="$(printf '%s' "$SRV_NAME" | tr -d ';[]')"
  SRV_ADDR="$(printf '%s' "$SRV_ADDR" | sed -E 's#^[a-zA-Z]+://##; s#/+$##')"
  [[ "$SRV_MOUNT" == /* ]] || SRV_MOUNT="/$SRV_MOUNT"
  [[ "$SRV_PORT" =~ ^[0-9]+$ ]] || die "Port muss eine Zahl sein"
  [ -f "$BUTTRC" ] && cp "$BUTTRC" "$BUTTRC.alt-$(date +%Y%m%d-%H%M%S)"
  umask 077
  cat > "$BUTTRC" <<EOF
#This is a configuration file for butt (broadcast using this tool)
# Angelegt von butt-web/install.sh – weitere Einstellungen in der BUTT-Oberfläche

[main]
num_of_srv = 1
server = $SRV_NAME
srv_ent = $SRV_NAME
num_of_icy = 0
check_for_update = 0
connect_at_startup = 0

[$SRV_NAME]
address = $SRV_ADDR
port = $SRV_PORT
password = $SRV_PASS
type = 1
tls = 0
mount = $SRV_MOUNT
usr = $SRV_USER
EOF
  umask 022
  unset SRV_PASS
  "$BACKUP_TOOL" backup >/dev/null
  ok "Server-Profil '$SRV_NAME' angelegt und gesichert (Icecast, Eingang = PipeWire-Standard)"
else
  warn "Kein BUTT-Server eingerichtet – Installer im Terminal erneut starten oder BUTT einmal am Desktop einrichten"
fi

# --------------------------------------------------------------------- #
step "5/6  Dienste einrichten und starten"
for f in butt-engine.service butt-engine2.service butt-web.service; do
  sed "s/__USER__/$RUN_USER/g; s/__UID__/$RUN_UID/g" "$APP_DIR/deploy/$f" | sudo tee "/etc/systemd/system/$f" >/dev/null
done
if [ ! -f /etc/default/butt-web ]; then
  sed "s/__USER__/$RUN_USER/g" "$APP_DIR/deploy/butt-web.env" | sudo tee /etc/default/butt-web >/dev/null
  ok "Konfiguration angelegt: /etc/default/butt-web"
else
  sudo sed -i 's/^AUDIO_DEVICE=studio_capture$/AUDIO_DEVICE=pipewire/; s/^MONITOR_LATENCY_MS=20$/MONITOR_LATENCY_MS=60/' /etc/default/butt-web
  ok "Konfiguration beibehalten: /etc/default/butt-web"
fi
TMP_SUDOERS="$(mktemp)"
sed "s/__USER__/$RUN_USER/g" "$APP_DIR/deploy/sudoers-butt-web" > "$TMP_SUDOERS"
if sudo visudo -cqf "$TMP_SUDOERS"; then
  sudo install -m 0440 -o root -g root "$TMP_SUDOERS" /etc/sudoers.d/butt-web
  ok "Engine-Neustart aus der Oberfläche erlaubt"
else
  warn "sudoers-Regel ungültig – Engine-Neustart aus der Oberfläche nicht möglich"
fi
rm -f "$TMP_SUDOERS"

WEB_PORT="$(grep -E '^WEB_PORT=' /etc/default/butt-web | cut -d= -f2 | tr -d '"' || true)"
WEB_PORT="${WEB_PORT:-8080}"

sudo systemctl daemon-reload
sudo systemctl stop butt-web.service 2>/dev/null || true
PORT_PID="$(sudo ss -ltnpH "sport = :$WEB_PORT" 2>/dev/null | grep -oE 'pid=[0-9]+' | head -1 | cut -d= -f2 || true)"
if [ -n "$PORT_PID" ]; then
  PORT_UNIT="$(ps -o unit= -p "$PORT_PID" 2>/dev/null | xargs || true)"
  PORT_DESC="${PORT_UNIT:-$(ps -o comm= -p "$PORT_PID" 2>/dev/null | xargs)}"
  if [[ "$PORT_UNIT" == *.service ]] && has_tty \
     && yes_no "Port $WEB_PORT ist von $PORT_UNIT belegt. Diesen Dienst stoppen und abschalten?"; then
    sudo systemctl disable --now "$PORT_UNIT"
    ok "$PORT_UNIT gestoppt und abgeschaltet"
  else
    warn "Port $WEB_PORT ist belegt von $PORT_DESC – Dienst stoppen oder WEB_PORT in /etc/default/butt-web ändern"
  fi
fi

ENGINES="butt-engine.service"
if ! grep -qE '^BUTT2_ENABLED=0' /etc/default/butt-web; then
  ENGINES="$ENGINES butt-engine2.service"
else
  sudo systemctl disable --now -q butt-engine2.service 2>/dev/null || true
fi
# shellcheck disable=SC2086
sudo systemctl enable -q $ENGINES butt-web.service
# shellcheck disable=SC2086
sudo systemctl restart $ENGINES butt-web.service
case "$ENGINES" in *engine2*) ok "Zweite BUTT-Instanz für Server 2 aktiv (Port 1257)" ;; esac
printf '    %swarte auf den Start …%s' "$D" "$N"
WEB_UP=0
ENGINE_UP=0
for _ in $(seq 1 30); do
  HEALTH="$(curl -fsS -m 2 "http://127.0.0.1:$WEB_PORT/api/health" 2>/dev/null || true)"
  if [ -n "$HEALTH" ]; then
    WEB_UP=1
    if printf '%s' "$HEALTH" | grep -q '"engine_reachable":true'; then ENGINE_UP=1; break; fi
  fi
  printf '.'
  sleep 1
done
echo
[ "$WEB_UP" -eq 1 ] && ok "Web-Oberfläche läuft" || warn "Web-Oberfläche antwortet nicht – journalctl -u butt-web -n 50"
[ "$ENGINE_UP" -eq 1 ] && ok "BUTT läuft und antwortet" || warn "BUTT antwortet noch nicht – journalctl -u butt-engine -n 50"

# Andere Streaming-Dienste teilen sich Eingang und Kopfhörerbuchse
OTHER="$(systemctl list-units --type=service --state=running --no-legend 2>/dev/null | awk '{print $1}' | grep -iE 'streampi|stream-pi' || true)"
if [ -n "$OTHER" ]; then
  warn "Läuft parallel: $OTHER – bei Bedarf stoppen mit: sudo systemctl disable --now $OTHER"
fi

# --------------------------------------------------------------------- #
step "6/6  Vollbild auf dem Pi-Display"
KIOSK_NOTE=""
if [ "${BUTT_WEB_KIOSK:-1}" = "0" ]; then
  ok "Übersprungen (BUTT_WEB_KIOSK=0)"
elif ! command -v chromium >/dev/null && ! command -v chromium-browser >/dev/null; then
  warn "Chromium nicht gefunden (Pi OS Lite?) – Vollbild-Autostart übersprungen"
else
  chmod +x "$APP_DIR/deploy/kiosk.sh"
  mkdir -p "$RUN_HOME/.config/autostart"
  cat > "$RUN_HOME/.config/autostart/butt-web-kiosk.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=BUTT Studio Control
Comment=Öffnet die BUTT-Oberfläche im Vollbild
Exec=$APP_DIR/deploy/kiosk.sh
Terminal=false
X-GNOME-Autostart-enabled=true
DESKTOP
  ok "Oberfläche öffnet sich nach dem Hochfahren automatisch im Vollbild"

  chmod +x "$APP_DIR"/tools/*.sh
  mkdir -p "$RUN_HOME/.local/share/applications"
  cat > "$RUN_HOME/.local/share/applications/butt-einstellungen.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=BUTT-Einstellungen
Comment=BUTT mit Oberfläche öffnen (Server, Audio, Konfiguration)
Exec=$APP_DIR/tools/butt-settings.sh
Icon=butt
Terminal=false
Categories=AudioVideo;Audio;
DESKTOP
  ok "Menüeintrag 'BUTT-Einstellungen' angelegt"

  if command -v raspi-config >/dev/null && sudo raspi-config nonint do_blanking 1 >/dev/null 2>&1; then
    ok "Bildschirm schaltet sich nicht mehr ab"
  fi
  if ! grep -rqsE '^[[:space:]]*autologin-user=[^[:space:]]+' /etc/lightdm/lightdm.conf /etc/lightdm/lightdm.conf.d/; then
    warn "Automatische Desktop-Anmeldung scheint aus – einschalten mit: sudo raspi-config nonint do_boot_behaviour B4"
  fi
  OTHER_KIOSK="$(grep -lsiE 'kiosk' "$RUN_HOME/.config/labwc/autostart" "$RUN_HOME/.config/wayfire.ini" \
    "$RUN_HOME"/.config/autostart/*.desktop "$RUN_HOME/.config/lxsession/LXDE-pi/autostart" \
    /etc/xdg/lxsession/LXDE-pi/autostart 2>/dev/null | grep -v 'butt-web-kiosk' || true)"
  if [ -n "$OTHER_KIOSK" ]; then
    warn "Weiterer Vollbild-Autostart gefunden: $OTHER_KIOSK – sonst öffnen sich zwei Fenster"
  fi
  if ! pgrep -u "$RUN_USER" -f 'deploy/kiosk.sh' >/dev/null; then
    KIOSK_NOTE="Das Vollbild erscheint nach dem nächsten Neustart (sudo reboot)."
  fi
fi

# --------------------------------------------------------------------- #
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
printf '\n%s%s  Fertig!%s\n' "$B" "$G" "$N"
printf '  Oberfläche:  %shttp://%s.local:%s%s' "$B" "$(hostname)" "$WEB_PORT" "$N"
[ -n "$IP" ] && printf '   oder  http://%s:%s' "$IP" "$WEB_PORT"
printf '\n  Update:      denselben Befehl einfach erneut ausführen\n'
printf '  Protokoll:   journalctl -u butt-web -u butt-engine -f\n'
if [ "${#WARNINGS[@]}" -gt 0 ]; then
  printf '\n%s  Hinweise:%s\n' "$Y" "$N"
  for w in "${WARNINGS[@]}"; do printf '   • %s\n' "$w"; done
fi
if [ -n "$KIOSK_NOTE" ] && [ "$NEED_REBOOT" -eq 0 ]; then
  printf '\n  %s\n' "$KIOSK_NOTE"
fi
if [ "$NEED_REBOOT" -eq 1 ]; then
  printf '\n%s  Bitte einmal neu starten, damit der USB-Stick erkannt wird:  sudo reboot%s\n' "$Y" "$N"
fi
echo
}

main "$@"
