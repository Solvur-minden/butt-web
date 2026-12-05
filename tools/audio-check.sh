#!/usr/bin/env bash
# =====================================================================
#  BUTT Web Control – Audio-Check
#  Misst Eingang (USB-Stick) und Live-Stream: Pegel, Rauschen,
#  Brummen und Aussetzer – und erklärt das Ergebnis.
#
#  Aufruf auf dem Pi:   bash /opt/butt-web/tools/audio-check.sh
#  Für den Stream-Teil muss BUTT gerade senden (On Air).
# =====================================================================
set -uo pipefail
export LC_ALL=C
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

IN_SECONDS=10
STREAM_SECONDS=15

main() {
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT

  local env_file=/etc/default/butt-web port token
  port="$(sed -nE 's/^WEB_PORT="?([0-9]+)"?.*/\1/p' "$env_file" 2>/dev/null | tail -1)"
  port="${port:-8080}"
  token="$(sed -nE 's/^WEB_TOKEN="?([^"]*)"?.*/\1/p' "$env_file" 2>/dev/null | tail -1)"
  API="http://127.0.0.1:$port"
  CURL_AUTH=()
  [ -n "$token" ] && CURL_AUTH=(-H "X-Token: $token")

  echo "===== BUTT-Web Audio-Check $(date '+%F %T') ====="

  # ------------------------------------------------------------------
  echo
  echo "## System"
  echo "PipeWire:       $(pipewire --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | tail -1 || echo '?')"
  echo "Standardquelle: $(pactl get-default-source 2>/dev/null || echo '?')"
  echo "Quellen:"
  pactl list short sources 2>/dev/null | grep -v '\.monitor' | awk '{print "  - " $2 "  (" $NF ")"}'
  local card
  card="$(arecord -l 2>/dev/null | grep -i usb | sed -nE 's/^card ([0-9]+):.*/\1/p' | head -1)"
  if [ -n "$card" ]; then
    echo "USB-Karte:      $card ($(arecord -l | grep -i usb | head -1 | sed -E 's/^card [0-9]+: ([^ ]+).*/\1/'))"
    echo "Mixer:"
    amixer -c "$card" 2>/dev/null | grep -E "Simple mixer|Capture|Mono:|Front Left:|Item0" | sed 's/^/  /'
  else
    echo "USB-Karte:      NICHT GEFUNDEN"
  fi
  echo "PipeWire-Takt:  $(pw-metadata -n settings 0 2>/dev/null | grep -oE "clock\.(force-)?(rate|quantum|min-quantum|max-quantum)' value:'[0-9]+" | sed "s/' value:'/=/" | tr '\n' ' ')"
  echo "Puffer/Fehler (pw-top):"
  local pwtop
  if [ -n "${AUDIO_CHECK_PWTOP_FILE:-}" ]; then pwtop="$(cat "$AUDIO_CHECK_PWTOP_FILE")"
  else pwtop="$(timeout 6 pw-top -b -n 2 2>/dev/null || true)"; fi
  printf '%s\n' "$pwtop" | awk '/ QUANT /{h=$0} $1 ~ /^[RC]$/ {row[$NF]=$0} END{if(h)print h; for(k in row) print row[k]}' | sed 's/^/  /'
  # Letzter Stand je Knoten: Aussetzer (ERR) und Kanalzahl
  printf '%s\n' "$pwtop" | awk '
    $1 ~ /^[RC]$/ && $9 ~ /^[0-9]+$/ { err[$NF]=$9; ch[$NF]=($11 ~ /^[0-9]+$/ ? $11 : 0) }
    END {
      for (n in err) {
        if (err[n] > 0) printf "  ⚠ %s Aussetzer bei %s\n", err[n], n
        if (n ~ /butt/ && ch[n] > 2) printf "  ⚠ BUTT öffnet %s Kanäle statt 2 – erhöht die Last stark (Installer erneut ausführen)\n", ch[n]
      }
    }'

  # ------------------------------------------------------------------
  echo
  echo "## Systemlast"
  system_load

  # ------------------------------------------------------------------
  echo
  echo "## Eingang ($IN_SECONDS s über PipeWire, so wie BUTT ihn bekommt)"
  local in_file="${AUDIO_CHECK_IN_FILE:-}"
  if [ -z "$in_file" ]; then
    in_file="$TMP/in.wav"
    if ! arecord -q -D pipewire -f S16_LE -r 48000 -c 1 -d "$IN_SECONDS" "$in_file" 2>"$TMP/in.err"; then
      echo "Aufnahme fehlgeschlagen: $(head -1 "$TMP/in.err")"
      in_file=""
    fi
  fi
  [ -n "$in_file" ] && analyze "$in_file" input

  # ------------------------------------------------------------------
  echo
  echo "## Live-Stream ($STREAM_SECONDS s vom Server, so wie die Hörer ihn bekommen)"
  local stream_file="${AUDIO_CHECK_STREAM_FILE:-}"
  if [ -z "$stream_file" ]; then
    local state url
    state="$(curl -fsS -m 4 "${CURL_AUTH[@]}" "$API/api/state" 2>/dev/null || true)"
    url="$(STATE="$state" python3 - <<'PY'
import json, os, re
try:
    s = json.loads(os.environ.get("STATE") or "{}")
except ValueError:
    s = {}
override = ""
try:
    for line in open("/etc/default/butt-web"):
        m = re.match(r'^MONITOR_STREAM_URL="?([^"\s]+)', line)
        if m:
            override = m.group(1)
except OSError:
    pass
if override:
    print(override); raise SystemExit
srv_cfg = s.get("servers") or {}
name = (s.get("stream") or {}).get("server") or srv_cfg.get("selected")
srv = next((x for x in srv_cfg.get("items", []) if x.get("name") == name), None)
if srv and srv.get("address"):
    host = re.sub(r"^[a-z]+://", "", srv["address"].strip(), flags=re.I).rstrip("/")
    port = f":{srv['port']}" if srv.get("port") else ""
    mount = srv.get("mount") or "/"
    if not mount.startswith("/"):
        mount = "/" + mount
    print(f"{'https' if srv.get('tls') else 'http'}://{host}{port}{mount}")
PY
)"
    local live
    live="$(printf '%s' "$state" | grep -o '"state":"live"' | head -1)"
    if [ -z "$url" ]; then
      echo "Keine Stream-Adresse gefunden (Server-Profil fehlt?) – übersprungen"
    elif [ -z "$live" ]; then
      echo "BUTT sendet gerade nicht – Stream in der Oberfläche starten und Skript erneut ausführen"
      echo "Adresse wäre: $url"
    else
      echo "Adresse: $url"
      timeout 12 ffprobe -v error -show_entries stream=codec_name,bit_rate,sample_rate,channels \
        -of default=nw=1 "$url" 2>/dev/null | tr '\n' ' ' | sed 's/^/Format:  /'
      echo
      stream_file="$TMP/stream.wav"
      timeout $((STREAM_SECONDS + 15)) ffmpeg -nostdin -hide_banner -loglevel error \
        -t "$STREAM_SECONDS" -i "$url" -vn -ac 1 -ar 48000 -y "$stream_file" 2>"$TMP/stream.err"
      if [ ! -s "$stream_file" ]; then
        echo "Stream nicht abrufbar: $(head -1 "$TMP/stream.err")"
        stream_file=""
        show_mounts "$url"
      elif [ -s "$TMP/stream.err" ]; then
        echo "Dekodier-Warnungen: $(wc -l < "$TMP/stream.err") (z. B. $(head -1 "$TMP/stream.err" | cut -c1-80))"
      fi
    fi
  fi
  [ -n "$stream_file" ] && analyze "$stream_file" stream

  echo
  echo "===== Ende – bitte alles ab der ersten =====-Zeile an Claude schicken ====="
}

# --------------------------------------------------------------------- #
# Prozessor, Spannung, Echtzeit-Priorität – typische Ursachen kurzer Aussetzer
system_load() {
  local thr bits
  if command -v vcgencmd >/dev/null; then
    thr="$(vcgencmd get_throttled 2>/dev/null | cut -d= -f2)"
    echo "Spannung/Takt:  ${thr:-?}"
    if [ -n "$thr" ]; then
      bits=$((thr))
      [ $((bits & 0x1)) -ne 0 ] && echo "  ⚠ JETZT Unterspannung – Netzteil zu schwach (offizielles 5,1-V/3-A-Netzteil nutzen)"
      [ $((bits & 0x4)) -ne 0 ] && echo "  ⚠ JETZT gedrosselt – Pi wird langsamer"
      [ $((bits & 0x10000)) -ne 0 ] && echo "  ⚠ Seit dem Start gab es Unterspannung"
      [ $((bits & 0x40000)) -ne 0 ] && echo "  ⚠ Seit dem Start wurde gedrosselt"
      [ $((bits & 0x50005)) -eq 0 ] && echo "  ✓ keine Unterspannung, keine Drosselung"
    fi
    echo "Temperatur:     $(vcgencmd measure_temp 2>/dev/null | cut -d= -f2)"
  fi
  echo "Auslastung:     $(cut -d' ' -f1-3 /proc/loadavg) (1/5/15 min, 4 Kerne)"
  echo "Top-Prozesse (CPU %):"
  top -b -n 2 -d 1 -w 200 2>/dev/null | awk '/^top -/{n++} n==2' \
    | awk 'f && $9+0 > 0.5 {printf "  %5s%%  %s\n", $9, $12} /PID/{f=1}' | head -8
  echo "Echtzeit-Priorität (RTPRIO):"
  ps -eo rtprio=,cls=,comm= 2>/dev/null | awk '$3 ~ /^(pipewire|wireplumber|butt|data-loop)/ {printf "  %-16s %s %s\n", $3, $2, $1}' | sort -u | head -8
  if ! ps -eLo rtprio=,comm= 2>/dev/null | awk '$2 ~ /data-loop|pipewire/ && $1 ~ /^[0-9]+$/ && $1 > 0 {f=1} END{exit !f}'; then
    echo "  ⚠ PipeWire läuft OHNE Echtzeit-Priorität – andere Programme können den Ton unterbrechen"
  fi
}

# --------------------------------------------------------------------- #
# Bei 404: welche Mountpoints bietet der Icecast-Server tatsächlich an?
show_mounts() {
  local base json
  base="$(printf '%s' "$1" | sed -E 's#^(https?://[^/]+).*#\1#')"
  json="$(curl -fsS -m 6 "$base/status-json.xsl" 2>/dev/null || true)"
  if [ -z "$json" ]; then
    echo "Server-Status ($base/status-json.xsl) nicht abrufbar"
    return
  fi
  echo "Laut Server aktive Streams:"
  JSON="$json" python3 - <<'PY'
import json, os
try:
    stats = json.loads(os.environ["JSON"]).get("icestats", {})
except ValueError:
    stats = {}
src = stats.get("source") or []
if isinstance(src, dict):
    src = [src]
if not src:
    print("  (keine – der Server empfängt gerade keinen Stream)")
for s in src:
    print(f"  - {s.get('listenurl', '?')}  ({s.get('listeners', '?')} Hörer)")
PY
}

# Messwert aus ffmpeg astats (Abschnitt "Overall") lesen
astat() { # astat DATEI FILTERKETTE SCHLÜSSEL
  local chain="$2"
  [ -n "$chain" ] && chain="$chain,"
  ffmpeg -nostdin -hide_banner -i "$1" -af "${chain}astats=metadata=0:reset=0" -f null - 2>&1 \
    | awk -v key="$3" '/Overall/{o=1} o && index($0, key ":"){sub(/.*: /, ""); print; exit}'
}

num() { # "-inf" & Co. robust in Zahl wandeln
  case "$1" in
    ''|*inf*|*nan*) echo "-120" ;;
    *) printf '%.1f' "$1" ;;
  esac
}

lt() { awk -v a="$1" -v b="$2" 'BEGIN{exit !(a < b)}'; }
gt() { awk -v a="$1" -v b="$2" 'BEGIN{exit !(a > b)}'; }

analyze() { # analyze DATEI input|stream
  local f="$1" kind="$2" rms peak floor hum50 hum100 hum hiss gaps dur
  rms="$(num "$(astat "$f" "" "RMS level dB")")"
  peak="$(num "$(astat "$f" "" "Peak level dB")")"
  floor="$(num "$(astat "$f" "" "Noise floor dB")")"
  hum50="$(num "$(astat "$f" "bandpass=f=50:width_type=q:width=6" "RMS level dB")")"
  hum100="$(num "$(astat "$f" "bandpass=f=100:width_type=q:width=6" "RMS level dB")")"
  hum="$hum50"; gt "$hum100" "$hum" && hum="$hum100"
  hiss="$(num "$(astat "$f" "highpass=f=3000:poles=2,highpass=f=3000:poles=2" "RMS level dB")")"
  # digitale Lücken (exakte Stille ≥ 20 ms) = Aussetzer
  gaps="$(ffmpeg -nostdin -hide_banner -i "$f" -af "silencedetect=n=-85dB:d=0.02" -f null - 2>&1 | grep -c 'silence_start')"
  dur="$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$f" 2>/dev/null | cut -d. -f1)"

  printf 'Pegel:    RMS %s dBFS · Spitze %s dBFS · Grundrauschen %s dBFS\n' "$rms" "$peak" "$floor"
  printf 'Anteile:  Brummen (50/100 Hz) %s dB · Rauschen (>3 kHz) %s dB\n' "$hum" "$hiss"
  printf 'Lücken:   %s Aussetzer in %s s\n' "$gaps" "${dur:-?}"

  echo "Bewertung:"
  if lt "$rms" -100; then
    echo "  • Komplett digitale Stille – Eingang stumm geschaltet oder falsche Quelle"
    return
  fi
  if [ "$gaps" -gt 0 ]; then
    if [ "$kind" = input ]; then
      echo "  • AUSSETZER schon am Eingang → Puffer/USB-Problem auf dem Pi (pw-top-Spalte ERR beachten)"
    else
      echo "  • AUSSETZER im Stream → wenn der Eingang sauber ist: Netzwerk oder BUTT-Puffer"
    fi
  else
    echo "  • Keine Aussetzer gefunden"
  fi
  if [ "$kind" = input ]; then
    if gt "$rms" -45; then
      echo "  • Pegel ohne Sprache ist HOCH (> −45 dBFS) – bei ausgeschaltetem Mikro sollte er unter −60 liegen"
    elif gt "$rms" -60; then
      echo "  • Leises Grundgeräusch (−60…−45 dBFS) – in Sprechpausen hörbar"
    else
      echo "  • Grundgeräusch niedrig – in Ordnung"
    fi
    if gt "$rms" -60; then
      if gt "$hum" "$(awk -v r="$rms" 'BEGIN{print r-6}')"; then
        echo "  • Überwiegend BRUMMEN → Masseschleife/Kabel/Abschirmung, nicht die Verstärkung"
      elif gt "$hiss" "$(awk -v r="$rms" 'BEGIN{print r-8}')"; then
        echo "  • Überwiegend RAUSCHEN → Eingangsverstärkung zu hoch (Mic-Regler am Stick runter)"
      else
        echo "  • Gemischtes Geräusch (weder klar Brummen noch Rauschen)"
      fi
    fi
  fi
}

main "$@"
