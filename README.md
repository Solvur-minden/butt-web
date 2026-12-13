# BUTT Web Control

Touch- und Desktop-taugliche Studio-Oberfläche für eine im Hintergrund laufende
**BUTT**-Instanz (Broadcast Using This Tool) auf dem Raspberry Pi 4 – mit
Abhören über die Kopfhörerbuchse des Pi.

```
 Browser / Kiosk ──HTTP+WS──▶ FastAPI (butt-web.service, :8080)
                                 │  butt -a 127.0.0.1 -p 1256 -S/-s/-d/-u
                                 ├──────────────────────────▶ BUTT (butt-engine.service, Xvfb)
                                 │                               ▲
   USB-Stick (Mikro/Line) ──▶ PipeWire ──────────────────────────┘  Gerät "pipewire"
                                 ├──▶ VU-Meter (Web)
                                 └──▶ Abhören ──▶ AUX-Kopfhörerbuchse des Pi
                                        Eingang direkt (Loopback, ~20 ms)
                                        oder Live-Stream vom Server (ffmpeg, verzögert)
```

## Projektstruktur

```
butt-web/
├── backend/
│   ├── main.py             FastAPI-App, REST, WebSocket-Hub, Static-Serving
│   ├── butt_controller.py  BUTT-CLI, Status-Polling, Zustandsautomat, systemd
│   ├── monitor.py          Abhören über AUX: Eingang direkt / Live-Stream, Lautstärke
│   ├── audio_meter.py      L/R-Pegel (Peak/RMS dBFS), Hotplug-Reconnect
│   ├── buttrc.py           Server-Profile aus ~/.buttrc (ohne Passwörter)
│   └── settings.py         Konfiguration über Umgebungsvariablen
├── frontend/
│   ├── index.html
│   ├── styles.css          Design „Abendstudio“ (dunkel, große Sendezeit, Meter-Band)
│   ├── fonts/              Instrument Sans (OFL), eingebettet
│   └── app.js              Canvas-Meter, Live-Verbindung, Bedienlogik
├── install.sh              Installer & Updater (curl … | bash)
├── deploy/
│   ├── butt-engine.service BUTT headless als Dienst
│   ├── butt-engine2.service zweite BUTT-Instanz für Server 2 (Port 1257)
│   ├── butt-web.service    Web-Interface als Dienst
│   ├── butt-web.env        → /etc/default/butt-web
│   ├── kiosk.sh            Vollbild-Oberfläche auf dem Pi-Display (Autostart)
│   └── sudoers-butt-web    → /etc/sudoers.d/butt-web (nur Engine-Neustart)
├── tools/
│   ├── audio-check.sh      misst Eingang und Live-Stream, erklärt Probleme
│   └── butt-settings.sh    BUTT mit Oberfläche öffnen, danach Dienst wieder starten
├── dev/
│   ├── fake_butt.py        simulierter BUTT für die Entwicklung
│   └── buttrc.example
└── requirements.txt
```

## Schnellinstallation (empfohlen)

Im Terminal des Pi als normaler Benutzer (nicht als root):

```bash
curl -fsSL https://raw.githubusercontent.com/Solvur-minden/butt-web/main/install.sh | bash
```

Der Installer richtet alles ein (Pakete, Audio, BUTT-Server-Profil, Dienste) und startet
BUTT und die Oberfläche. Beides startet danach bei jedem Hochfahren automatisch, und auf dem
Pi-Display öffnet sich die Oberfläche im Vollbild (abschaltbar mit `BUTT_WEB_KIOSK=0 bash install.sh`).

**Update:**

```bash
bash /opt/butt-web/install.sh
```

Lädt die neueste Version von GitHub, startet die Dienste neu – offene Oberflächen (auch das
Vollbild am Pi) laden sich selbst neu. Die Einstellungen in `/etc/default/butt-web` und
`~/.buttrc` bleiben erhalten.

## Manuelle Installation auf Raspberry Pi OS (mit PipeWire)

Nur nötig, wenn du den Installer nicht verwenden willst.
Alle Befehle als normaler Benutzer; `$USER` und `$(id -u)` werden automatisch eingesetzt.

**1. Pakete**

```bash
sudo apt update
sudo apt install -y butt xvfb python3-venv libportaudio2 ffmpeg pulseaudio-utils unzip
```

**2. USB-Stick als Eingang prüfen**

```bash
sudo arecord -l        # muss "USB Audio Device" als CAPTURE-Gerät zeigen
pactl list short sources   # muss eine alsa_input.usb-… Quelle zeigen
```

Fehlt der Stick und `sudo dmesg | grep snd-usb` meldet `cannot find the slot for index 0`,
die Zeile `options snd-usb-audio index=0` in `/etc/modprobe.d/` auskommentieren und neu starten.

**3. PipeWire auch ohne Desktop-Anmeldung starten**

```bash
sudo loginctl enable-linger "$USER"
```

**4. BUTT einmalig einrichten** (am Desktop oder per VNC, siehe Fehlersuche)

- Server-Profile anlegen (Adresse, Port, Mount, Passwort)
- *Settings → Audio*: Gerät **pipewire** wählen
- *Settings → Main*: „Check for updates“ deaktivieren (Dialoge blockieren den Headless-Betrieb)
- *Save settings*, danach BUTT am Desktop **schließen** (sonst zwei Instanzen auf Port 1256)

Läuft noch eine andere Streaming-App (z. B. StreamPi) als Dienst, diese vorher stoppen und
deaktivieren – sie würde Eingang und Kopfhörerbuchse ebenfalls benutzen.

**5. Projekt und Python-Umgebung**

```bash
cd ~ && unzip -o butt-web.zip
sudo mkdir -p /opt/butt-web && sudo chown "$USER": /opt/butt-web
cp -r ~/butt-web/backend ~/butt-web/frontend ~/butt-web/deploy ~/butt-web/requirements.txt /opt/butt-web/
python3 -m venv /opt/butt-web/venv
/opt/butt-web/venv/bin/pip install -r /opt/butt-web/requirements.txt
```

**6. Dienste, Konfiguration und Rechte installieren**

```bash
cd /opt/butt-web/deploy
for f in butt-engine.service butt-web.service; do
  sed "s/__USER__/$USER/g; s/__UID__/$(id -u)/g" "$f" | sudo tee /etc/systemd/system/"$f" >/dev/null
done
sed "s/__USER__/$USER/g" butt-web.env | sudo tee /etc/default/butt-web >/dev/null
sed "s/__USER__/$USER/g" sudoers-butt-web | sudo tee /etc/sudoers.d/butt-web >/dev/null
sudo chmod 0440 /etc/sudoers.d/butt-web && sudo visudo -cf /etc/sudoers.d/butt-web
```

**7. Starten und prüfen**

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now butt-engine.service butt-web.service
systemctl status butt-engine butt-web --no-pager
curl -s localhost:8080/api/health
```

Die Oberfläche ist jetzt unter `http://<pi-adresse>:8080/` erreichbar.

**8. Vollbild auf dem Pi-Display (optional)**

```bash
chmod +x /opt/butt-web/deploy/kiosk.sh
mkdir -p ~/.config/autostart
printf '[Desktop Entry]\nType=Application\nName=BUTT Studio Control\nExec=/opt/butt-web/deploy/kiosk.sh\n' \
  > ~/.config/autostart/butt-web-kiosk.desktop
```

`kiosk.sh` wartet auf die Oberfläche und öffnet sie in Chromium im Vollbild (eigenes Profil,
Mauszeiger ausgeblendet). Voraussetzung: automatische Desktop-Anmeldung
(`sudo raspi-config nonint do_boot_behaviour B4`).

## Konfiguration (`/etc/default/butt-web`)

| Variable | Standard | Bedeutung |
|---|---|---|
| `BUTT_BIN` | auto | `butt-client`, sonst `butt` |
| `BUTT_HOST` / `BUTT_PORT` | `127.0.0.1` / `1256` | Command-Server von BUTT |
| `BUTT_CONFIG` | `~/.buttrc` | Quelle der Server-Profile (wird bei Änderung neu geladen) |
| `BUTT_POLL_INTERVAL` | `1.0` | Status-Abfrage in s (BUTT erlaubt max. 1/s) |
| `BUTT_CONNECT_TIMEOUT` | `20` | Warnung, wenn „Verbinde …“ länger dauert |
| `BUTT_SERVICE` | `butt-engine.service` | leer = kein systemd-Dienst |
| `BUTT_RESTART_CMD` | `sudo -n … restart …` | leer = Neustart-Button deaktiviert |
| `BUTT2_ENABLED` | `1` | zweiter Server (zweite BUTT-Instanz); `0` = abschalten |
| `BUTT2_PORT` / `BUTT2_SERVICE` | `1257` / `butt-engine2.service` | Command-Port und Dienst der zweiten Instanz |
| `AUDIO_DEVICE` | `pipewire` | Eingang fürs VU-Meter, `demo` = Testsignal |
| `METER_HZ` | `40` | WebSocket-Rate der Pegel (10–60) |
| `METER_CLIP_DBFS` | `-0.3` | Schwelle der Clip-LED |
| `METER_INCLUDE_BUTT_GAIN` | `1` | Meter zeigt den Sendepegel inkl. BUTTs Gain-Regler; `0` = nur Eingang |
| `MONITOR_SINK` | auto (bcm2835) | PipeWire-Ausgang fürs Abhören (`pactl list short sinks`) |
| `MONITOR_SOURCE` | Standardquelle | Eingang fürs direkte Abhören (`pactl list short sources`) |
| `MONITOR_STREAM_URL` | aus Server-Profil | Adresse für „Live-Stream“, falls abweichend |
| `MONITOR_LATENCY_MS` | `20` | Latenz beim direkten Abhören |
| `MONITOR_DEFAULT_MODE` | `off` | Abhören nach dem Start: `off`, `input`, `live` |
| `WEB_HOST` / `WEB_PORT` | `0.0.0.0` / `8080` | `127.0.0.1` = nur lokaler Kiosk |
| `WEB_TOKEN` | – | Zugriffsschutz: einmal `/?token=…` öffnen, wird im Browser gemerkt |

Nach Änderungen: `sudo systemctl restart butt-web`.

## Bedienung

Aufbau: oben das Meter als breites Band, links groß die Sendezeit mit Servern und Sendeknopf, rechts die Regler (Pegel, Kopfhörer, Abhören).

- **Live gehen** – den hellen Knopf unten links antippen. Während des Verbindens ist er gelb umrandet – Tippen bricht ab. Auf Sendung wird er rot, die Sendezeit leuchtet auf, daneben steht, seit wann gesendet wird.
- **Sendung beenden** – den roten Knopf *gedrückt halten*, bis er sich von links nach rechts gefüllt hat.
- **Server 1 / Server 2** – die Felder über dem Knopf antippen und ein Profil wählen. Ist ein zweiter Server gewählt,
  startet und stoppt **ein** Knopf beide gleichzeitig (BUTT selbst kann nur einen Server; dafür läuft
  eine zweite BUTT-Instanz `butt-engine2.service` auf Port 1257 mit einer Kopie der Profile).
  *Kein zweiter Server* = nur Server 1. Die Auswahl bleibt über Neustarts erhalten. Während der Sendung sind die Karten gesperrt.
- **Pegel** – Eingangsverstärkung des USB-Sticks; der Strich ist 100 %. Wirkt auf Stream, Meter und Abhören; darüber wird digital verstärkt (Zahl wird orange). Bleibt nach Neustart erhalten.
  Die Zahl darüber ist die **Gesamtverstärkung in dB**: Eingang + BUTTs eigener Gain-Regler (und Mixer). Darunter steht live, was davon in BUTT eingestellt ist („BUTT +6,0 dB“). Steht der Regler auf dem Strich, entspricht die Zahl genau dem Wert in BUTT.
  BUTTs Gain lässt sich nicht fernsteuern – ändern über das Menü **„BUTT-Einstellungen“**; die Anzeige übernimmt den neuen Wert sofort.
  Änderungen am Eingang von außen (alsamixer, wpctl, …) erscheinen ebenfalls sofort.
- **Kopfhörer** – Lautstärke der 3,5-mm-Buchse, stufenlos mit Handy-Lautstärkekurve (wie bei Android, links ≈ −58 dB … rechts 0 dB), sodass jeder Regelweg etwa gleich viel lauter klingt. Die Taste daneben schaltet stumm; lauter stellen hebt die Stummschaltung auf.
- **Abhören** – was auf dem Kopfhörer zu hören ist:
  - *Eingang*: das Signal vom USB-Stick ohne spürbare Verzögerung
  - *Live-Stream*: der echte Stream vom Server, wie ihn die Hörer bekommen – einige Sekunden verzögert. Ist der Stream nicht online, wartet die Anzeige und verbindet automatisch, sobald er läuft. Zählt am Server als ein Hörer.
  - **Live-Adresse** (unten rechts im Regler-Feld): die Adresse, unter der die Hörer den Stream öffnen, selbst eintragen – z. B. `segenswelle.de:8000/mgm-kutenhausen`. *Automatisch* nimmt wieder die Adresse aus dem Server-Profil.
- **Meter** – zeigt den **Sendepegel** (Eingang + BUTT-Gain), also das, was bei den Hörern ankommt. Hell = RMS, blass = Spitze, feiner Strich = gehaltene Spitze (1,5 s). Die Punkte neben den Werten werden rot, wenn übersteuert wird (auch erst durch BUTTs Verstärkung). Antippen setzt sie zurück. Ein eingeschalteter BUTT-Kompressor ist nicht eingerechnet.
- **Sendername** oben links: `STATION_NAME` in `/etc/default/butt-web`.
- **Pi-Display (Kiosk)** – rundum bleibt ein Rand ohne Bedienelemente, weil Touchscreens dort ungenau reagieren; Kopf- und Statusleiste sind reine Anzeige.
- **BUTT neu starten** – im Server-Fenster (und automatisch im Sendebereich, wenn BUTT nicht antwortet) *gedrückt halten*. Gesperrt, solange gesendet wird.

## Fehlersuche

**Automatischer Audio-Check** (Pegel, Rauschen, Brummen, Aussetzer – Eingang und Live-Stream):

```bash
bash /opt/butt-web/tools/audio-check.sh
```

```bash
journalctl -u butt-web -f            # Web-Interface (inkl. Abhören)
journalctl -u butt-engine -f         # BUTT
butt -a 127.0.0.1 -p 1256 -S         # BUTT direkt abfragen
pactl list short sinks               # Ausgänge (AUX = …bcm2835…)
pactl list short sources             # Eingänge (USB = alsa_input.usb-…)
```

| Symptom | Ursache / Lösung |
|---|---|
| Kein Pegel, „Kein Eingang gefunden“ | USB-Stick nicht als Soundkarte erkannt → Schritt 2 |
| „PipeWire nicht erreichbar“ | Linger fehlt (Schritt 3) oder `XDG_RUNTIME_DIR` falsch (`id -u` prüfen) |
| „AUX nicht gefunden“ | `snd_bcm2835.enable_headphones=1` nötig; Ausgangsname per `MONITOR_SINK` setzen |
| Live-Stream: „nicht online“ | Stream läuft nicht oder Mount stimmt nicht → `MONITOR_STREAM_URL` setzen |
| „pactl fehlt“ / „ffmpeg fehlt“ | Pakete aus Schritt 1 installieren |
| Engine offline direkt nach dem Start | BUTT hängt in einem Dialog (Update-Hinweis, Config-Fehler) → per VNC nachsehen |
| Neustart: „Keine Berechtigung“ | sudoers-Datei fehlt oder Benutzername falsch (Schritt 6) |
| Server-Liste leer | `BUTT_CONFIG` zeigt auf eine andere Datei als `-c` in butt-engine.service |

**BUTT-Einstellungen ändern** (Server-Profile, Audio-Gerät, Konfiguration importieren):

```bash
bash /opt/butt-web/tools/butt-settings.sh
```

Hält den Dienst an, schließt das Vollbild und öffnet BUTT auf dem Pi-Display. Nach „Save“ und
Schließen von BUTT läuft alles wieder automatisch. Am Pi auch über das Menü: *BUTT-Einstellungen*.

**BUTT-Oberfläche per VNC ansehen** (ohne Pi-Display):

```bash
sudo apt install -y x11vnc
x11vnc -display :99 -localhost -once        # auf dem Pi
ssh -L 5900:localhost:5900 <user>@<pi>       # am Rechner, dann VNC-Viewer auf localhost:5900
```

## Entwicklung ohne Pi

```bash
pip install -r requirements.txt
chmod +x dev/fake_butt.py
cd backend
BUTT_BIN=../dev/fake_butt.py BUTT_CONFIG=../dev/buttrc.example \
BUTT_SERVICE= AUDIO_DEVICE=demo WEB_PORT=8080 python main.py
```

Ohne PipeWire zeigt der Abhör-Bereich einen Fehler, der Rest läuft normal.
`touch /tmp/fake-butt.down` simuliert eine ausgefallene Engine. API-Doku: `http://localhost:8080/api/docs`.

## API

| Methode | Pfad | Body |
|---|---|---|
| GET | `/api/state` · `/api/health` | – |
| POST | `/api/stream/start` | `{"server": "Name"}` (optional) |
| POST | `/api/stream/stop` | – |
| POST | `/api/metadata` | `{"title": "…"}` |
| POST | `/api/monitor/mode` | `{"mode": "off" \| "input" \| "live"}` |
| POST | `/api/monitor/volume` | `{"volume": 0–100}` |
| POST | `/api/monitor/mute` | `{"muted": true}` |
| POST | `/api/monitor/url` | `{"url": "http://…"}` (`null` = automatisch) |
| POST | `/api/input/volume` | `{"volume": 0–150}` (Eingangspegel) |
| POST | `/api/servers/select` | `{"name": "…"}` |
| POST | `/api/servers/reload` · `/api/engine/restart` | – |
| WS | `/ws` | Nachrichten `state`, `toast`, `m` (Pegel) |
