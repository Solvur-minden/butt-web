#!/usr/bin/env python3
"""
Simulierter BUTT-Client für die UI-Entwicklung ohne Raspberry Pi.

Verhält sich auf der Kommandozeile wie `butt -a HOST -p PORT <befehl>` und
speichert den Zustand in /tmp/fake-butt.json. Nutzung:

    chmod +x dev/fake_butt.py
    BUTT_BIN=$PWD/dev/fake_butt.py BUTT_CONFIG=$PWD/dev/buttrc.example \
    BUTT_SERVICE= AUDIO_DEVICE=demo python backend/main.py

`touch /tmp/fake-butt.down` simuliert eine nicht erreichbare Engine
(`/tmp/fake-butt-1257.down` nur die zweite Instanz).
"""

import json
import os
import random
import sys
import time

STATE = "/tmp/fake-butt.json"  # pro Port: /tmp/fake-butt-<port>.json
DOWN = "/tmp/fake-butt.down"


def load():
    try:
        with open(STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"connect_at": None, "rec_at": None, "song": "", "last_status": 0, "server": None}


def save(s):
    with open(STATE, "w") as f:
        json.dump(s, f)


def main(argv):
    args = argv[1:]
    port = "1256"
    host = "127.0.0.1"
    cmd, param = None, None
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-a", "-p"):
            if a == "-a":
                host = args[i + 1]
            else:
                port = args[i + 1]
            i += 2
            continue
        if a in ("-s", "-u"):
            cmd = a
            if i + 1 < len(args):
                param = args[i + 1]
                i += 1
        elif a in ("-d", "-r", "-t", "-n", "-S", "-q"):
            cmd = a
        i += 1

    global STATE
    if port != "1256":
        STATE = f"/tmp/fake-butt-{port}.json"
    if os.path.exists(DOWN) or os.path.exists(f"/tmp/fake-butt-{port}.down"):
        print(f"No butt instance running on {host} at port {port}")
        return 1

    s = load()
    now = time.time()
    time.sleep(0.02)

    if cmd == "-s":
        s["connect_at"] = now
        s["server"] = param
    elif cmd == "-d":
        s["connect_at"] = None
    elif cmd == "-r":
        s["rec_at"] = now
    elif cmd == "-t":
        s["rec_at"] = None
    elif cmd == "-n":
        s["rec_at"] = now
    elif cmd == "-u":
        s["song"] = param or ""
    elif cmd == "-S":
        if now - s.get("last_status", 0) < 0.9:
            print("Error: You may only request one status packet per second")
            return 1
        s["last_status"] = now
        ca, ra = s["connect_at"], s["rec_at"]
        connected = ca is not None and now - ca > 2.0
        connecting = ca is not None and not connected
        lv = round(-14 - random.random() * 8, 1)
        print(f"connected: {int(connected)}")
        print(f"connecting: {int(connecting)}")
        print(f"recording: {int(ra is not None)}")
        print("signal present: 1")
        print("signal absent: 0")
        print(f"stream seconds: {int(now - ca - 2) if connected else 0}")
        print(f"stream kBytes: {int((now - ca - 2) * 16) if connected else 0}")
        print(f"record seconds: {int(now - ra) if ra else 0}")
        print(f"record kBytes: {int((now - ra) * 40) if ra else 0}")
        print(f"volume left: {lv}")
        print(f"volume right: {round(lv - 1.2, 1)}")
        print(f"song: {s['song']}")
        print(f"record path: /home/pi/recordings/sendung_{time.strftime('%Y%m%d')}.mp3")
        print(f"listeners: {random.randint(3, 9) if connected else 0}")
    save(s)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
