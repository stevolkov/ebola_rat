#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
Tests de la console web simple (sans navigateur, sans Telegram) :
  - authentification HTTP Basic (401/200), garde CSRF/JSON ;
  - API : etat, sessions, selection, labels, commandes, diffusion, serveur ;
  - evenements : reponses, fichiers, shell (deduit des reponses), rejeu ;
  - fichiers : liste, telechargement, Range, types forces en piece jointe,
    protection contre les traversees de chemin ;
  - fichiers statiques : CSP, ids utilises par app.js presents dans index.html ;
  - integration bot : chargement WEB_* dans load_config (si telegram installe).

Usage : python test_web_console.py
"""

import base64
import hashlib
import json
import os
import re
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import multiclient_server as ms
from bot_supervisor import BotSupervisor
from telegram_control import RemoteServerControl, ServerControl
from web_console import WebConsole

RESULTS = []

# Faux script ebolarat.py : enregistre les arguments recus et fabrique un
# faux APK sans lancer Gradle. IP 10.9.9.9 => echec simule.
STUB_BUILD_SCRIPT = r'''# -*- coding: utf-8 -*-
import json, os, sys, time
args = sys.argv[1:]
def val(flag):
    for i, a in enumerate(args):
        if a == flag and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return None
ip = val("-i")
out = val("-o")
print("stub build start ip=" + str(ip), flush=True)
if ip == "10.9.9.9":
    print("stub build failure", flush=True)
    sys.exit(2)
if val("-p") == "4444":
    time.sleep(0.7)
else:
    time.sleep(0.2)
info = {"argv": args, "ip": ip, "port": val("-p"), "out": out,
        "icon": val("--app-icon"), "token": val("--token"),
        "app_name": val("--app-name"), "ui": val("--ui"),
        "icon_visible": "--icon" in args}
with open(os.path.splitext(out)[0] + ".json", "w", encoding="utf-8") as fh:
    json.dump(info, fh)
with open(out, "wb") as fh:
    fh.write(b"FAKEAPK" + str(ip).encode("utf-8"))
print("BUILD SUCCESSFUL stub", flush=True)
sys.exit(0)
'''

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")

# Faux bot Telegram pour tester le superviseur (aucun reseau Telegram).
STUB_BOT_SCRIPT = r'''# -*- coding: utf-8 -*-
import json, os, sys, time
marker = os.environ.get("BOT_STUB_MARKER")
if marker:
    with open(marker, "w", encoding="utf-8") as fh:
        json.dump({"control_url": os.environ.get("EBOLARAT_CONTROL_URL"),
                   "control_token": os.environ.get("EBOLARAT_CONTROL_TOKEN"),
                   "pid": os.getpid()}, fh)
print("stub bot started pid=" + str(os.getpid()), flush=True)
exit_after = os.environ.get("BOT_STUB_EXIT_AFTER")
if exit_after:
    time.sleep(float(exit_after))
    print("stub bot crash", flush=True)
    sys.exit(3)
while True:
    time.sleep(0.2)
'''


def check(name, cond, detail=""):
    ok = bool(cond)
    RESULTS.append((name, ok))
    print(("  [PASS] " if ok else "  [FAIL] ") + name
          + ((" -> " + str(detail)) if (detail and not ok) else ""))
    return ok


def free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_until(pred, timeout=5.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def hget(headers, name):
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return ""


class FakeClient:
    """Client TCP minimal : hello + lecture des frames, reponses manuelles."""

    def __init__(self, port, device_id, model, diag=""):
        self.device_id = device_id
        self.model = model
        self.diag = diag
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.sock.settimeout(None)
        self.received = []
        self.lock = threading.Lock()
        self._stop = False
        self._thread = threading.Thread(target=self._read_loop, daemon=True)

    def start(self):
        self._thread.start()
        body = {
            "clientId": self.device_id,
            "info": {"model": self.model, "sdk": "34", "manufacturer": "Fake"},
        }
        if self.diag:
            body["diag"] = self.diag
        self.send_frame("hello", json.dumps(body).encode("utf-8"))

    def send_frame(self, action, payload=b""):
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        header = {
            "clientId": self.device_id,
            "sessionId": "",
            "action": action,
            "type": "command",
            "payloadLength": len(payload),
            "ts": int(time.time() * 1000),
        }
        hb = json.dumps(header).encode("utf-8")
        self.sock.sendall(struct.pack("!I", len(hb)) + hb + payload)

    def _read_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    def _read_loop(self):
        try:
            while not self._stop:
                lb = self._read_exact(4)
                if lb is None:
                    break
                hl = struct.unpack("!I", lb)[0]
                hb = self._read_exact(hl)
                if hb is None:
                    break
                header = json.loads(hb.decode("utf-8"))
                pl = header.get("payloadLength", 0)
                payload = self._read_exact(pl) if pl > 0 else b""
                if payload is None:
                    break
                action = header.get("action", "")
                text = payload.decode("utf-8", "ignore")
                with self.lock:
                    self.received.append((action, text))
                if action == "ping":
                    self.send_frame("pong", "")
        except Exception:
            pass

    def wait_for(self, action, count=1, timeout=3.0):
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                found = [p for (a, p) in self.received if a == action]
            if len(found) >= count:
                return found
            time.sleep(0.05)
        return []

    def wait_payload(self, action, expected, timeout=3.0):
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                found = [p for (a, p) in self.received
                         if a == action and p.strip() == expected]
            if found:
                return found
            time.sleep(0.05)
        return []

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except Exception:
            pass


def request(base, method, path, body=None, auth=("admin", "secret"), headers=None,
            mutation=True, expect_json=True):
    """Retourne (status, headers, data, raw)."""
    hdrs = {}
    if auth is not None:
        token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode("utf-8")).decode("ascii")
        hdrs["Authorization"] = "Basic " + token
    if method in ("POST", "DELETE") and mutation:
        hdrs["X-Requested-With"] = "ebola-console"
    data = None
    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(body, bytes):
            data = body
            hdrs.setdefault("Content-Type", "application/json")
        else:
            data = str(body).encode("utf-8")
    for key, value in (headers or {}).items():
        if value is None:
            hdrs.pop(key, None)
        else:
            hdrs[key] = value
    req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read()
            if expect_json:
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except Exception:
                    parsed = None
                return resp.status, dict(resp.headers), parsed, raw
            return resp.status, dict(resp.headers), None, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        if expect_json:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except Exception:
                parsed = None
            return exc.code, dict(exc.headers), parsed, raw
        return exc.code, dict(exc.headers), None, raw


def get_events(base, after=0):
    status, _headers, data, _raw = request(base, "GET", f"/api/events?after={after}")
    if status != 200 or not isinstance(data, dict):
        return []
    return data.get("events", [])


def get_state(base):
    status, _headers, data, _raw = request(base, "GET", "/api/state")
    return data if status == 200 and isinstance(data, dict) else {}


def last_event_id(base):
    status, _headers, data, _raw = request(base, "GET", "/api/events?after=0")
    if status != 200 or not isinstance(data, dict):
        return 0
    return data.get("last_id", 0)


def wait_events(base, after, predicate, timeout=3.0):
    end = time.time() + timeout
    events = []
    while time.time() < end:
        events = get_events(base, after)
        if predicate(events):
            return events
        time.sleep(0.05)
    return events


def wait_state(base, predicate, timeout=3.0):
    end = time.time() + timeout
    state = {}
    while time.time() < end:
        state = get_state(base)
        if state and predicate(state):
            return state
        time.sleep(0.05)
    return state


def wait_build_done(base, timeout=8.0):
    end = time.time() + timeout
    data = {}
    while time.time() < end:
        status, _headers, data, _raw = request(base, "GET", "/api/build/state")
        job = data.get("job") if isinstance(data, dict) else None
        if status == 200 and isinstance(job, dict) and job.get("status") != "running":
            return data
        time.sleep(0.05)
    return data


def env_token_value(path):
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("EBOLARAT_TOKEN="):
            return stripped.split("=", 1)[1].strip()
    return None


def get_bot_state(base):
    status, _headers, data, _raw = request(base, "GET", "/api/bot/state")
    return data if status == 200 and isinstance(data, dict) else {}


def wait_bot_state(base, predicate, timeout=6.0):
    end = time.time() + timeout
    data = {}
    while time.time() < end:
        data = get_bot_state(base)
        if data and predicate(data):
            return data
        time.sleep(0.05)
    return data


def file_event(events, name):
    return [e for e in events if e.get("type") == "file_saved" and e.get("file") == name]


def main():
    print("=== Tests console web ===")
    tmp_dir = tempfile.mkdtemp(prefix="ebola_web_test_")
    dumps = os.path.join(tmp_dir, "Dumps")
    os.makedirs(dumps, exist_ok=True)
    old_dump = ms.DUMP_DIR
    ms.DUMP_DIR = dumps
    old_marker_env = os.environ.get("BOT_STUB_MARKER")
    control = None
    console = None
    clients = []

    try:
        # --- 1. config / demarrage -----------------------------------------
        print("\n== Demarrage et authentification ==")
        empty_console = WebConsole(control=None, password="")
        refused = False
        try:
            empty_console.start()
        except ValueError:
            refused = True
        check("mot de passe vide refuse au demarrage", refused)

        # Faux depot pour la compilation APK (sous-processus ebolarat.py stub).
        build_root = os.path.join(tmp_dir, "build_root")
        config_dir = os.path.join(build_root, "Android_Code", "app", "src", "main",
                                  "java", "com", "example", "reverseshell2")
        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "config.java"), "w", encoding="utf-8") as fh:
            fh.write("// config factice pour les tests\n")
        for gradlew_name in ("gradlew", "gradlew.bat"):
            with open(os.path.join(build_root, "Android_Code", gradlew_name),
                      "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\n")
        with open(os.path.join(build_root, "ebolarat.py"), "w", encoding="utf-8") as fh:
            fh.write(STUB_BUILD_SCRIPT)
        builds_out = os.path.join(tmp_dir, "web_builds")

        # Faux bot Telegram pour le superviseur (script enfant factice).
        bot_root = os.path.join(tmp_dir, "bot_root")
        os.makedirs(bot_root, exist_ok=True)
        with open(os.path.join(bot_root, ".env"), "w", encoding="utf-8") as fh:
            fh.write("TELEGRAM_BOT_TOKEN=123456:TEST\nTELEGRAM_ADMIN_IDS=42\n")
        with open(os.path.join(bot_root, "ebolarat_bot.py"), "w", encoding="utf-8") as fh:
            fh.write(STUB_BOT_SCRIPT)
        bot_marker = os.path.join(tmp_dir, "bot_marker.json")
        os.environ["BOT_STUB_MARKER"] = bot_marker
        supervisor = BotSupervisor(bot_root, control_url="http://127.0.0.1:9999/remote",
                                   control_token="remote-secret")
        control_token = "web-control-secret"

        port = free_port()
        pending_file = os.path.join(tmp_dir, "pending_commands.json")
        control = ServerControl(host="127.0.0.1", port=port, auth_token=None,
                                pending_file=pending_file)
        ok, msg = control.start()
        check("serveur multiclient demarre", ok, msg)
        console = WebConsole(control, host="127.0.0.1", port=0, user="admin",
                             password="secret", dumps_dir=dumps,
                             project_root=build_root, builds_dir=builds_out,
                             control_token=control_token, bot_supervisor=supervisor)
        console.start()
        base = f"http://127.0.0.1:{console.port}"
        check("console web demarree sur port ephemere",
              console.running and console.port > 0, console.port)

        status, headers, _data, _raw = request(base, "GET", "/api/state", auth=None)
        check("GET /api/state sans identifiants -> 401", status == 401, status)
        check("challenge Basic present",
              "basic" in hget(headers, "WWW-Authenticate").lower(),
              hget(headers, "WWW-Authenticate"))
        status, _h, _d, _r = request(base, "GET", "/api/state",
                                     auth=("admin", "mauvais"))
        check("mauvais mot de passe -> 401", status == 401, status)
        status, _h, _d, _r = request(base, "GET", "/api/state",
                                     headers={"Authorization": "Basic !!!"})
        check("en-tete Authorization invalide -> 401", status == 401, status)
        status, _h, _d, _r = request(base, "GET", "/files/nope.jpg", auth=None)
        check("fichier sans identifiants -> 401", status == 401, status)

        status, _h, data, _r = request(base, "GET", "/api/state")
        check("GET /api/state authentifie -> 200 ok",
              status == 200 and isinstance(data, dict) and data.get("ok") is True,
              (status, data))
        srv = (data or {}).get("server", {})
        check("etat serveur running + compteurs",
              srv.get("running") is True and srv.get("session_count") == 0
              and srv.get("pending_commands") == 0, srv)
        check("etat initial : aucune session", data.get("sessions") == [], data.get("sessions"))

        # --- 2. fichiers statiques -----------------------------------------
        print("\n== Fichiers statiques et garde-fous ==")
        status, headers, _d, raw = request(base, "GET", "/", expect_json=False)
        index_html = raw.decode("utf-8", "replace")
        check("GET / sert index.html", status == 200 and "EbolaRAT" in index_html, status)
        check("CSP stricte sur index.html",
              "script-src 'self'" in hget(headers, "Content-Security-Policy"),
              hget(headers, "Content-Security-Policy"))
        check("index.html sans script/style inline",
              "onclick=" not in index_html and "style=" not in index_html
              and 'src="/app.js"' in index_html)
        status, _h, _d, raw = request(base, "GET", "/app.js", expect_json=False)
        app_js = raw.decode("utf-8", "replace")
        check("GET /app.js", status == 200 and "POLL_MS" in app_js, status)
        status, _h, _d, raw = request(base, "GET", "/app.css", expect_json=False)
        app_css = raw.decode("utf-8", "replace")
        check("GET /app.css", status == 200 and "--accent" in app_css, status)

        js_ids = set(re.findall(r"el\('([A-Za-z0-9_-]+)'\)", app_js))
        html_ids = set(re.findall(r'id="([^"]+)"', index_html))
        missing_ids = sorted(js_ids - html_ids)
        check("tous les ids utilises par app.js existent dans index.html",
              not missing_ids, missing_ids)
        arg_targets = set(re.findall(r'data-arg-input="#([A-Za-z0-9_-]+)"', index_html))
        check("cibles data-arg-input presentes dans index.html",
              arg_targets and arg_targets.issubset(html_ids), sorted(arg_targets - html_ids))

        status, _h, data, _r = request(base, "GET", "/api/inconnu")
        check("route API inconnue -> 404", status == 404 and data.get("ok") is False, status)
        status, _h, data, _r = request(base, "POST", "/api/server/restart", body={},
                                       mutation=False)
        check("POST sans X-Requested-With -> 403", status == 403, status)
        status, _h, data, _r = request(base, "POST", "/api/broadcast",
                                       body=b'{"command":"getIP"}',
                                       headers={"Content-Type": "text/plain"})
        check("POST mauvais Content-Type -> 415", status == 415, status)
        status, _h, data, _r = request(base, "POST", "/api/broadcast", body=b"{bad")
        check("POST JSON invalide -> 400", status == 400, status)

        # --- 3. client, selection, labels ----------------------------------
        print("\n== Clients, selection, labels ==")
        c1 = FakeClient(port, "client-web-1", "Pixel Test")
        clients.append(c1)
        c1.start()
        check("client 1 authentifie",
              wait_until(lambda: len(control.sessions()) == 1 and control.sessions()[0]["alive"]))
        state = wait_state(base, lambda st: len(st.get("sessions", [])) == 1)
        sessions = state.get("sessions", [])
        check("session visible dans /api/state",
              len(sessions) == 1 and sessions[0]["client_id"] == "client-web-1"
              and sessions[0]["model"] == "Pixel Test" and sessions[0]["shell"] is False,
              sessions)
        sid1 = sessions[0]["session_id"] if sessions else ""
        events = get_events(base, 0)
        check("evenements de connexion presents",
              any(e.get("type") == "session_authenticated" and e.get("client_id") == "client-web-1"
                  for e in events), [e.get("type") for e in events])

        status, _h, data, _r = request(base, "POST", f"/api/sessions/{sid1}/select", body={})
        check("selection du client actif", status == 200 and data.get("ok") is True, data)
        state = get_state(base)
        active = state.get("server", {}).get("active") or {}
        check("session marquee active",
              active.get("session_id") == sid1
              and any(s["session_id"] == sid1 and s["is_active"] for s in state["sessions"]),
              active)
        status, _h, data, _r = request(base, "POST", "/api/sessions/inconnu/select", body={})
        check("selection session inconnue refusee", data.get("ok") is False, data)

        status, _h, data, _r = request(base, "POST", f"/api/sessions/{sid1}/label",
                                       body={"label": "PhoneA"})
        check("label applique", status == 200 and data.get("ok") is True, data)
        state = get_state(base)
        check("label visible dans l'etat", state["sessions"][0]["label"] == "PhoneA",
              state["sessions"][0])
        status, _h, data, _r = request(base, "POST", f"/api/sessions/{sid1}/label",
                                       body={"label": "1invalide"})
        check("label invalide refuse", data.get("ok") is False, data)
        status, _h, data, _r = request(base, "DELETE", "/api/labels/PhoneA", mutation=False)
        check("DELETE sans X-Requested-With -> 403", status == 403, status)
        status, _h, data, _r = request(base, "DELETE", "/api/labels/PhoneA")
        check("label supprime", status == 200 and data.get("ok") is True, data)
        state = get_state(base)
        check("label efface dans l'etat", state["sessions"][0]["label"] is None,
              state["sessions"][0])
        status, _h, data, _r = request(base, "DELETE", "/api/labels/Inconnu")
        check("suppression label inconnu refusee", data.get("ok") is False, data)

        # --- 4. commandes et reponses --------------------------------------
        print("\n== Commandes, reponses, evenements ==")
        before = last_event_id(base)
        status, _h, data, _r = request(base, "POST", f"/api/sessions/{sid1}/command",
                                       body={"command": "deviceInfo"})
        check("commande deviceInfo envoyee",
              status == 200 and data.get("ok") is True and data.get("queued") is False, data)
        got = c1.wait_for("cmd", 1)
        check("client recoit la commande", got and got[-1].strip() == "deviceInfo", got)
        events = wait_events(base, before,
                             lambda evs: any(e.get("type") == "command" for e in evs))
        cmd_events = [e for e in events if e.get("type") == "command"]
        check("evenement commande journalise",
              cmd_events and cmd_events[-1].get("command") == "deviceInfo"
              and cmd_events[-1].get("client_id") == "client-web-1"
              and cmd_events[-1].get("shell") is False, cmd_events)

        before_resp = last_event_id(base)
        c1.send_frame("deviceinfo", '{"model":"Pixel Test","sdk":34}')
        events = wait_events(base, before_resp,
                             lambda evs: any(e.get("type") == "response" for e in evs))
        resp = [e for e in events if e.get("type") == "response"]
        check("reponse client remontee dans les evenements",
              resp and resp[-1].get("action") == "deviceinfo"
              and "Pixel Test" in resp[-1].get("text", "")
              and resp[-1].get("client_id") == "client-web-1", resp)

        status, _h, data, _r = request(base, "POST", f"/api/sessions/{sid1}/command",
                                       body={"command": "   "})
        check("commande vide refusee -> 400", status == 400, status)
        status, _h, data, _r = request(base, "POST", f"/api/sessions/{sid1}/command",
                                       body={"command": "x" * 4001})
        check("commande trop longue refusee -> 400", status == 400, status)
        status, _h, data, _r = request(base, "POST", "/api/sessions/session-inconnue/command",
                                       body={"command": "getIP"})
        check("commande a session inconnue refusee",
              status == 200 and data.get("ok") is False and data.get("error"), data)

        before = last_event_id(base)
        c1.send_frame("bye", "Goodbye\n")
        c1.close()
        check("client 1 deconnecte", wait_until(lambda: len(control.sessions()) == 0))
        events = wait_events(base, before,
                             lambda evs: any(e.get("type") == "session_closed" for e in evs))
        check("evenement session_closed present",
              any(e.get("type") == "session_closed" and e.get("client_id") == "client-web-1"
                  for e in events), [e.get("type") for e in events])

        # --- 5. diffusion, shell -------------------------------------------
        print("\n== Diffusion et shell ==")
        c1 = FakeClient(port, "client-web-1", "Pixel Test")
        c2 = FakeClient(port, "client-web-2", "Fake Two")
        clients.extend([c1, c2])
        c1.start()
        c2.start()
        state = wait_state(base, lambda st: len(st.get("sessions", [])) == 2)
        check("deux clients connectes", len(state.get("sessions", [])) == 2,
              state.get("sessions"))
        sid1 = next(s["session_id"] for s in state["sessions"] if s["client_id"] == "client-web-1")
        sid2 = next(s["session_id"] for s in state["sessions"] if s["client_id"] == "client-web-2")

        status, _h, data, _r = request(base, "POST", "/api/broadcast", body={"command": ""})
        check("diffusion vide refusee -> 400", status == 400, status)
        before = last_event_id(base)
        status, _h, data, _r = request(base, "POST", "/api/broadcast",
                                       body={"command": "getIP"})
        check("diffusion getIP a 2 clients",
              status == 200 and data.get("ok") is True and data.get("sent") == 2
              and data.get("total") == 2, data)
        check("les deux clients recoivent la diffusion",
              c1.wait_payload("cmd", "getIP") and c2.wait_payload("cmd", "getIP"),
              (c1.received, c2.received))
        events = wait_events(base, before,
                             lambda evs: any(e.get("type") == "broadcast" for e in evs))
        bc = [e for e in events if e.get("type") == "broadcast"]
        check("evenement broadcast journalise",
              bc and bc[-1].get("command") == "getIP" and bc[-1].get("sent") == 2
              and bc[-1].get("total") == 2, bc)

        # shell deduit d'une reponse (ex: lance par Telegram)
        state = get_state(base)
        check("shell inactif au depart",
              all(s["shell"] is False for s in state["sessions"]), state["sessions"])
        c1.send_frame("shell", "----------Starting Shell----------\n")
        state = wait_state(base, lambda st: any(
            s["client_id"] == "client-web-1" and s["shell"] for s in st.get("sessions", [])))
        check("shell actif deduit de la reponse Starting Shell",
              any(s["client_id"] == "client-web-1" and s["shell"] for s in state["sessions"]),
              state.get("sessions"))
        c1.send_frame("shell", "----------Exiting Shell----------")
        state = wait_state(base, lambda st: all(
            not s["shell"] for s in st.get("sessions", [])))
        check("shell inactif deduit de la reponse Exiting Shell",
              all(not s["shell"] for s in state.get("sessions", [])), state.get("sessions"))

        # shell via le web
        before = last_event_id(base)
        status, _h, data, _r = request(base, "POST", f"/api/sessions/{sid1}/command",
                                       body={"command": "shell"})
        check("commande shell envoyee", data.get("ok") is True, data)
        check("client recoit shell", c1.wait_payload("cmd", "shell"), c1.received)
        state = wait_state(base, lambda st: any(
            s["session_id"] == sid1 and s["shell"] for s in st.get("sessions", [])))
        check("shell actif cote web apres commande",
              any(s["session_id"] == sid1 and s["shell"] for s in state["sessions"]),
              state.get("sessions"))
        c1.send_frame("shell", "----------Starting Shell----------\n")
        before_shell = last_event_id(base)
        status, _h, data, _r = request(base, "POST", f"/api/sessions/{sid1}/command",
                                       body={"command": "ls /sdcard"})
        check("commande shell envoyee au client", data.get("ok") is True, data)
        check("client recoit la ligne shell",
              c1.wait_payload("cmd", "ls /sdcard"), c1.received)
        events = wait_events(base, before_shell,
                             lambda evs: any(e.get("type") == "command" for e in evs))
        cmd = [e for e in events if e.get("type") == "command"]
        check("evenement commande marque shell=true",
              cmd and cmd[-1].get("shell") is True and cmd[-1].get("command") == "ls /sdcard",
              cmd)
        c1.send_frame("shell-result", "DCIM\nDownload\n")
        events = wait_events(base, before_shell,
                             lambda evs: any(e.get("type") == "response"
                                             and e.get("action") == "shell-result" for e in evs))
        check("sortie shell-result remontee",
              any(e.get("action") == "shell-result" and "DCIM" in e.get("text", "")
                  for e in events), events)
        before_exit = last_event_id(base)
        status, _h, data, _r = request(base, "POST", f"/api/sessions/{sid1}/command",
                                       body={"command": "exit"})
        check("commande exit envoyee", data.get("ok") is True, data)
        check("client recoit exit", c1.wait_payload("cmd", "exit"), c1.received)
        c1.send_frame("shell", "----------Exiting Shell----------")
        state = wait_state(base, lambda st: any(
            s["session_id"] == sid1 and not s["shell"] for s in st.get("sessions", [])))
        check("shell inactif apres exit",
              any(s["session_id"] == sid1 and not s["shell"] for s in state["sessions"]),
              state.get("sessions"))
        events = get_events(base, before_exit)
        exits = [e for e in events if e.get("type") == "command" and e.get("command") == "exit"]
        check("evenement exit marque shell=true", exits and exits[-1].get("shell") is True, exits)

        # shell nettoye a la deconnexion
        c2.send_frame("shell", "----------Starting Shell----------\n")
        state = wait_state(base, lambda st: any(
            s["session_id"] == sid2 and s["shell"] for s in st.get("sessions", [])))
        check("shell actif sur client 2", any(
            s["session_id"] == sid2 and s["shell"] for s in state["sessions"]),
            state.get("sessions"))
        c2.send_frame("bye", "Goodbye\n")
        c2.close()
        check("client 2 deconnecte", wait_until(lambda: len(control.sessions()) == 1))
        state = wait_state(base, lambda st: len(st.get("sessions", [])) == 1)
        check("shell oublie apres deconnexion",
              all(not s["shell"] for s in state["sessions"]), state.get("sessions"))

        # --- 6. fichiers ---------------------------------------------------
        print("\n== Fichiers recus ==")
        img_name = "Image_client-web-1_20260101-120000.jpg"
        vid_name = "Video_client-web-1_20260101-120001.mp4"
        img_data = b"\xff\xd8\xff\xe0FAKEJPEGDATA"
        vid_data = bytes(range(256)) * 4
        with open(os.path.join(dumps, img_name), "wb") as fh:
            fh.write(img_data)
        with open(os.path.join(dumps, vid_name), "wb") as fh:
            fh.write(vid_data)
        with open(os.path.join(dumps, "evil.html"), "wb") as fh:
            fh.write(b"<script>alert(1)</script>")
        with open(os.path.join(dumps, ".cache.part"), "wb") as fh:
            fh.write(b"cache")
        with open(os.path.join(tmp_dir, "secret.txt"), "wb") as fh:
            fh.write(b"TOP SECRET")

        status, _h, data, _r = request(base, "GET", "/api/files")
        files = data.get("files", []) if isinstance(data, dict) else []
        names = {f["name"]: f for f in files}
        check("liste des fichiers Dumps", status == 200 and data.get("ok") is True
              and img_name in names and vid_name in names and "evil.html" in names,
              list(names))
        check("fichiers caches (.part) exclus", ".cache.part" not in names, list(names))
        check("types et urls des fichiers",
              names[img_name]["kind"] == "image" and names[vid_name]["kind"] == "video"
              and "evil.html" in names and names["evil.html"]["kind"] == "file"
              and names[img_name]["url"].startswith("/files/"), names.get(img_name))

        img_url = urllib.parse.quote(img_name)
        status, headers, _d, raw = request(base, "GET", f"/files/{img_url}", expect_json=False)
        check("image servie en ligne", status == 200 and raw == img_data
              and hget(headers, "Content-Type") == "image/jpeg"
              and hget(headers, "Content-Disposition").startswith("inline"),
              (status, hget(headers, "Content-Type"), hget(headers, "Content-Disposition")))
        check("en-tetes de securite fichier",
              hget(headers, "X-Content-Type-Options") == "nosniff"
              and "sandbox" in hget(headers, "Content-Security-Policy"),
              hget(headers, "Content-Security-Policy"))

        status, headers, _d, raw = request(base, "GET", f"/files/{img_url}?download=1",
                                         expect_json=False)
        check("telechargement force en piece jointe",
              status == 200 and raw == img_data
              and hget(headers, "Content-Disposition").startswith("attachment"),
              hget(headers, "Content-Disposition"))

        vid_url = urllib.parse.quote(vid_name)
        status, headers, _d, raw = request(base, "GET", f"/files/{vid_url}",
                                           headers={"Range": "bytes=10-19"},
                                           expect_json=False)
        check("Range 10-19 -> 206 + Content-Range",
              status == 206 and raw == vid_data[10:20]
              and hget(headers, "Content-Range") == f"bytes 10-19/{len(vid_data)}"
              and hget(headers, "Content-Length") == "10"
              and hget(headers, "Accept-Ranges") == "bytes",
              (status, hget(headers, "Content-Range"), len(raw)))
        status, headers, _d, raw = request(base, "GET", f"/files/{vid_url}",
                                           headers={"Range": "bytes=-16"},
                                           expect_json=False)
        check("Range suffixe -16 -> 206",
              status == 206 and raw == vid_data[-16:], (status, len(raw)))
        status, headers, _d, raw = request(base, "GET", f"/files/{vid_url}",
                                           expect_json=False)
        check("video complete 200",
              status == 200 and raw == vid_data
              and hget(headers, "Content-Type") == "video/mp4")
        status, headers, _d, _raw = request(base, "GET", f"/files/{vid_url}",
                                            headers={"Range": "bytes=99999-"},
                                            expect_json=False)
        check("Range hors limites -> 416",
              status == 416 and hget(headers, "Content-Range") == f"bytes */{len(vid_data)}",
              (status, hget(headers, "Content-Range")))

        status, headers, _d, raw = request(base, "GET", "/files/evil.html", expect_json=False)
        check("fichier HTML force en telechargement octet-stream",
              status == 200 and raw == b"<script>alert(1)</script>"
              and hget(headers, "Content-Type") == "application/octet-stream"
              and hget(headers, "Content-Disposition").startswith("attachment"),
              (status, hget(headers, "Content-Type"), hget(headers, "Content-Disposition")))

        for evil_path in ("/files/%2e%2e%2fsecret.txt", "/files/..%5csecret.txt",
                          "/files/..%2fDumps%2f" + img_url):
            status, _h, _d, raw = request(base, "GET", evil_path, expect_json=False)
            check(f"traversee refusee: {evil_path}", status == 404 and b"TOP SECRET" not in raw,
                  (status, raw[:40]))
        status, _h, _d, _raw = request(base, "GET", "/files/absent.jpg", expect_json=False)
        check("fichier absent -> 404", status == 404, status)

        # fichier binaire recu via un evenement file_saved
        before_file = last_event_id(base)
        status, _h, data, _r = request(base, "POST", f"/api/sessions/{sid1}/command",
                                       body={"command": "takepic 0"})
        check("commande takepic 0 envoyee", data.get("ok") is True, data)
        check("client recoit takepic 0", c1.wait_payload("cmd", "takepic 0"), c1.received)
        c1.send_frame("takepic-image", base64.b64encode(b"NEWJPEGDATA"))
        check("fichier cree dans Dumps",
              wait_until(lambda: any(
                  n.startswith("Image_client-web-1_") and "20260101" not in n
                  for n in os.listdir(dumps)
                  if not n.startswith(".")), timeout=4.0),
              os.listdir(dumps))
        events = wait_events(base, before_file,
                             lambda evs: any(e.get("type") == "file_saved" for e in evs))
        saved = [e for e in events if e.get("type") == "file_saved"]
        check("evenement file_saved emis",
              saved and saved[-1].get("kind") == "Image"
              and saved[-1].get("size") == len(b"NEWJPEGDATA")
              and saved[-1].get("file", "").startswith("Image_client-web-1_")
              and "path" not in saved[-1], saved)
        new_name = saved[-1].get("file") if saved else ""
        check("aucun chemin serveur expose dans l'evenement",
              bool(new_name) and "/" not in new_name and "\\" not in new_name, new_name)
        if new_name:
            status, headers, _d, raw = request(
                base, "GET", "/files/" + urllib.parse.quote(new_name), expect_json=False)
            check("fichier evenement accessible et decode",
                  status == 200 and raw == b"NEWJPEGDATA"
                  and hget(headers, "Content-Type") == "image/jpeg",
                  (status, hget(headers, "Content-Type"), raw[:20]))

        # --- 7. serveur : stop / restart -----------------------------------
        print("\n== Controle du serveur ==")
        before = last_event_id(base)
        status, _h, data, _r = request(base, "POST", "/api/server/stop", body={})
        check("arret serveur via API", status == 200 and data.get("ok") is True, data)
        state = wait_state(base, lambda st: st.get("server", {}).get("running") is False)
        check("etat serveur arrete", state.get("server", {}).get("running") is False)
        check("sessions videes apres arret", state.get("sessions") == [], state.get("sessions"))
        events = wait_events(base, before,
                             lambda evs: any(e.get("type") == "server_stopped" for e in evs))
        check("evenement server_stopped present",
              any(e.get("type") == "server_stopped" for e in events), events)

        status, _h, data, _r = request(base, "POST", "/api/server/stop", body={})
        check("second arret refuse proprement", data.get("ok") is False, data)
        status, _h, data, _r = request(base, "POST", "/api/broadcast",
                                       body={"command": "getIP"})
        check("diffusion refusee serveur arrete", data.get("ok") is False, data)
        status, _h, data, _r = request(base, "POST", f"/api/sessions/{sid1}/command",
                                       body={"command": "getIP"})
        check("commande refusee serveur arrete", data.get("ok") is False, data)

        before = last_event_id(base)
        status, _h, data, _r = request(base, "POST", "/api/server/start", body={})
        check("redemarrage serveur via API", status == 200 and data.get("ok") is True, data)
        state = wait_state(base, lambda st: st.get("server", {}).get("running") is True)
        check("etat serveur redemarre", state.get("server", {}).get("running") is True)
        events = wait_events(base, before,
                             lambda evs: any(e.get("type") == "server_started" for e in evs))
        check("evenement server_started present",
              any(e.get("type") == "server_started" for e in events), events)
        status, _h, data, _r = request(base, "POST", "/api/server/start", body={})
        check("second demarrage refuse proprement", data.get("ok") is False, data)
        status, _h, data, _r = request(base, "POST", "/api/server/restart", body={})
        check("restart serveur via API", status == 200 and data.get("ok") is True, data)
        state = get_state(base)
        check("serveur en ligne apres restart",
              state.get("server", {}).get("running") is True)

        # --- 7bis. compilation APK via le web ------------------------------
        print("\n== Compilation APK via le web ==")
        status, _h, data, _r = request(base, "GET", "/api/build/state")
        avail = (data or {}).get("availability", {})
        check("etat build : prerequis exposes",
              status == 200 and data.get("ok") is True and avail.get("supported") is True
              and avail.get("project") is True and avail.get("cli") is True
              and avail.get("legacy") is False and data.get("building") is False
              and data.get("job") is None and data.get("artifacts") == [],
              (status, data))

        # --- tokens : generation + historique ------------------------------
        status, _h, data, _r = request(base, "GET", "/api/tokens")
        check("historique tokens vide au depart",
              status == 200 and data.get("ok") is True and data.get("tokens") == [], data)
        status, _h, data, _r = request(base, "GET", "/api/tokens", auth=None)
        check("historique tokens protege par auth -> 401", status == 401, status)
        status, _h, data, _r = request(base, "POST", "/api/tokens/generate", body={},
                                       mutation=False)
        check("generation token sans X-Requested-With -> 403", status == 403, status)
        status, _h, data, _r = request(base, "POST", "/api/tokens/generate", body={})
        gen_token = (data or {}).get("token") or {}
        check("generation token aleatoire",
              status == 200 and data.get("ok") is True
              and str(gen_token.get("token", "")).startswith("eb_")
              and len(str(gen_token.get("token", ""))) >= 24
              and gen_token.get("uses") == 0, data)
        status, _h, data, _r = request(base, "GET", "/api/tokens")
        tokens_list = (data or {}).get("tokens") or []
        check("token genere present dans l'historique",
              any(t.get("token") == gen_token.get("token") for t in tokens_list),
              tokens_list)
        env_path = os.path.join(build_root, ".env")
        check("generation token ecrit EBOLARAT_TOKEN dans .env",
              env_token_value(env_path) == gen_token.get("token")
              and data.get("active_token") == gen_token.get("token"),
              (env_token_value(env_path), data.get("active_token")))
        check("token genere applique au serveur en cours",
              getattr(control, "auth_token", None) == gen_token.get("token"),
              getattr(control, "auth_token", None))
        from token_store import TokenStore, update_env_value
        env_test = os.path.join(tmp_dir, "env_test.env")
        with open(env_test, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("# commentaire\nFOO=bar\nEBOLARAT_TOKEN=ancien\nAUTRE=1\n")
        update_env_value(env_test, "EBOLARAT_TOKEN", "nouveau")
        with open(env_test, "r", encoding="utf-8") as fh:
            env_content = fh.read()
        check("update_env_value remplace en conservant le reste",
              "# commentaire" in env_content and "FOO=bar" in env_content
              and "AUTRE=1" in env_content
              and "EBOLARAT_TOKEN=nouveau" in env_content
              and "ancien" not in env_content, env_content)
        update_env_value(env_test, "NOUVELLE_CLE", "valeur")
        with open(env_test, "r", encoding="utf-8") as fh:
            env_content2 = fh.read()
        check("update_env_value ajoute une cle absente",
              "NOUVELLE_CLE=valeur" in env_content2, env_content2)
        store_path = os.path.join(tmp_dir, "tokens_persist.json")
        ts1 = TokenStore(store_path)
        t_entry = ts1.generate()
        ts1.record_use(t_entry["token"], "apk_test.apk")
        ts2 = TokenStore(store_path)
        reloaded = ts2.list()
        check("TokenStore persistant (relecture disque)",
              len(reloaded) == 1 and reloaded[0]["token"] == t_entry["token"]
              and reloaded[0]["uses"] == 1 and reloaded[0]["last_build"] == "apk_test.apk"
              and not os.path.exists(store_path + ".tmp"), reloaded)

        status, _h, data, _r = request(base, "POST", "/api/build/icon", body=PNG_1X1,
                                       headers={"Content-Type": "image/png"}, auth=None)
        check("upload icone sans identifiants -> 401", status == 401, status)
        status, _h, data, _r = request(base, "POST", "/api/build/icon", body=PNG_1X1)
        check("upload icone mauvais Content-Type -> 415", status == 415, status)
        status, _h, data, _r = request(base, "POST", "/api/build/icon",
                                       body=b"pas une image" * 10,
                                       headers={"Content-Type": "image/png"})
        check("upload icone contenu invalide -> 400",
              status == 400 and data.get("ok") is False, (status, data))
        status, _h, data, _r = request(base, "POST", "/api/build/icon", body=PNG_1X1,
                                       headers={"Content-Type": "image/png"})
        icon_token = data.get("token") if isinstance(data, dict) else None
        icon_url = data.get("url") if isinstance(data, dict) else ""
        check("upload icone PNG valide",
              status == 200 and data.get("ok") is True
              and isinstance(icon_token, str) and len(icon_token) >= 8
              and icon_url == f"/api/build/icon/{icon_token}", data)
        status, headers, _d, raw = request(base, "GET", icon_url, expect_json=False)
        check("apercu icone servi",
              status == 200 and raw == PNG_1X1
              and hget(headers, "Content-Type") == "image/png",
              (status, hget(headers, "Content-Type")))
        status, _h, _d, _r = request(base, "GET", icon_url, auth=None, expect_json=False)
        check("apercu icone protege par auth -> 401", status == 401, status)
        status, _h, _d, _r = request(base, "GET", "/api/build/icon/0123456789abcdef",
                                      expect_json=False)
        check("apercu icone inconnue -> 404", status == 404, status)

        invalid_cases = [
            ("IP manquante", {}),
            ("IP invalide", {"ip": "999.1.1.1"}),
            ("hote invalide", {"ip": "http://serveur"}),
            ("port invalide", {"ip": "10.0.0.5", "port": 70000}),
            ("port non numerique", {"ip": "10.0.0.5", "port": "abc"}),
            ("UI invalide", {"ip": "10.0.0.5", "ui": "autre"}),
            ("nom trop long", {"ip": "10.0.0.5", "app_name": "x" * 81}),
            ("token avec saut de ligne", {"ip": "10.0.0.5", "token": "abc\ndef"}),
            ("icone inconnue", {"ip": "10.0.0.5", "icon_token": "deadbeefdeadbeef"}),
        ]
        for label, body in invalid_cases:
            status, _h, data, _r = request(base, "POST", "/api/build/start", body=body)
            check(f"build refuse : {label}",
                  status == 400 and data.get("ok") is False and data.get("error"),
                  (label, status, data))
        status, _h, data, _r = request(base, "GET", "/api/build/state")
        check("aucun build lance apres validations refusees",
              data.get("building") is False and data.get("job") is None, data)

        build_body = {
            "ip": "10.0.0.5", "port": 4444, "app_name": "FAMa CONNECT",
            "apk_name": "FAMa CONNECT", "ui": "messenger",
            "icon_token": icon_token, "visible_icon": False, "token": "s3cret-token",
        }
        status, _h, data, _r = request(base, "POST", "/api/build/start", body=build_body)
        check("lancement build messenger -> 200",
              status == 200 and data.get("ok") is True and data.get("job", {}).get("id"),
              (status, data))
        status2, _h, data2, _r = request(base, "POST", "/api/build/start", body=build_body)
        check("second build simultane refuse -> 409",
              status2 == 409 and data2.get("ok") is False, (status2, data2))
        data = wait_build_done(base)
        job = data.get("job") or {}
        params = job.get("params") or {}
        check("build messenger termine avec succes",
              job.get("status") == "success" and data.get("building") is False
              and job.get("exit_code") == 0,
              (job.get("status"), job.get("error"), job.get("log", "")[-300:]))
        check("parametres du build conserves",
              params.get("ip") == "10.0.0.5" and params.get("port") == 4444
              and params.get("app_name") == "FAMa CONNECT"
              and params.get("apk_name") == "FAMa_CONNECT.apk"
              and params.get("ui") == "messenger" and params.get("visible_icon") is True
              and params.get("icon") is True and params.get("token_set") is True, params)
        expected_bytes = b"FAKEAPK10.0.0.5"
        check("artefact APK produit et reference",
              job.get("output_name") == "FAMa_CONNECT.apk"
              and job.get("output_url") == "/builds/FAMa_CONNECT.apk"
              and job.get("output_size") == len(expected_bytes)
              and job.get("sha256") == hashlib.sha256(expected_bytes).hexdigest(), job)
        check("journal de compilation capture",
              "stub build start ip=10.0.0.5" in job.get("log", "")
              and "BUILD SUCCESSFUL stub" in job.get("log", ""), job.get("log", "")[-200:])
        check("token jamais renvoye par l'API",
              "s3cret-token" not in json.dumps(data), "token present dans la reponse")
        status, _h, data_tokens, _r = request(base, "GET", "/api/tokens")
        by_token = {t["token"]: t for t in (data_tokens or {}).get("tokens", [])}
        check("token de build enregistre dans l'historique",
              "s3cret-token" in by_token and by_token["s3cret-token"]["uses"] == 1
              and by_token["s3cret-token"]["last_build"] == "FAMa_CONNECT.apk"
              and by_token["s3cret-token"]["last_used_at"], by_token.get("s3cret-token"))
        check("token de build synchronise avec .env et le serveur",
              env_token_value(env_path) == "s3cret-token"
              and data_tokens.get("active_token") == "s3cret-token"
              and getattr(control, "auth_token", None) == "s3cret-token",
              (env_token_value(env_path), data_tokens.get("active_token"),
               getattr(control, "auth_token", None)))
        status, _h, data, _r = request(
            base, "DELETE", f"/api/tokens/{gen_token.get('id')}")
        check("suppression token de l'historique",
              status == 200 and data.get("ok") is True, (status, data))
        status, _h, data, _r = request(base, "DELETE", "/api/tokens/ffffff")
        check("suppression token inconnu -> 404", status == 404, status)
        sidecar = os.path.join(builds_out, "FAMa_CONNECT.json")
        check("fichier de sortie et arguments du build",
              os.path.isfile(sidecar), sidecar)
        if os.path.isfile(sidecar):
            with open(sidecar, "r", encoding="utf-8") as fh:
                args_info = json.load(fh)
            argv = args_info.get("argv", [])
            check("arguments --build -i -p -o corrects",
                  "--build" in argv and args_info.get("ip") == "10.0.0.5"
                  and args_info.get("port") == "4444"
                  and args_info.get("out") == os.path.join(builds_out, "FAMa_CONNECT.apk"),
                  args_info)
            check("options --app-name/--ui/--token correctes",
                  args_info.get("app_name") == "FAMa CONNECT"
                  and args_info.get("ui") == "messenger"
                  and args_info.get("token") == "s3cret-token"
                  and "--icon" not in argv, args_info)
            icon_arg = args_info.get("icon") or ""
            check("icone transmise par --app-icon",
                  icon_arg.endswith(".png") and os.path.isfile(icon_arg)
                  and os.path.dirname(os.path.realpath(icon_arg)) == os.path.realpath(
                      os.path.join(builds_out, "icons")), icon_arg)

        status, headers, _d, raw = request(base, "GET", "/builds/FAMa_CONNECT.apk",
                                           expect_json=False)
        check("telechargement APK",
              status == 200 and raw == expected_bytes
              and hget(headers, "Content-Type") == "application/vnd.android.package-archive"
              and hget(headers, "Content-Disposition").startswith("attachment"),
              (status, hget(headers, "Content-Type"), len(raw)))
        status, _h, _d, _r = request(base, "GET", "/builds/FAMa_CONNECT.apk", auth=None,
                                      expect_json=False)
        check("telechargement APK protege -> 401", status == 401, status)
        for bad in ("/builds/%2e%2e%2fsecret.txt", "/builds/inconnu.apk",
                    "/builds/..%5csecret"):
            status, _h, _d, _r = request(base, "GET", bad, expect_json=False)
            check(f"artefact invalide refuse: {bad}", status == 404, status)
        status, _h, data, _r = request(base, "GET", "/api/build/state")
        arts = {a["name"]: a for a in data.get("artifacts", [])}
        check("APK listes dans les artefacts",
              "FAMa_CONNECT.apk" in arts
              and arts["FAMa_CONNECT.apk"]["size"] == len(expected_bytes)
              and arts["FAMa_CONNECT.apk"]["url"] == "/builds/FAMa_CONNECT.apk",
              data.get("artifacts"))

        classic_body = {
            "ip": "vps.example.com", "port": "3389", "app_name": "Test App",
            "apk_name": "../dossier/Test App", "ui": "classic",
            "visible_icon": True, "token": "",
        }
        status, _h, data, _r = request(base, "POST", "/api/build/start", body=classic_body)
        check("lancement build classique", status == 200 and data.get("ok") is True,
              (status, data))
        data = wait_build_done(base)
        job = data.get("job") or {}
        params = job.get("params") or {}
        check("build classique reussi et nom nettoye",
              job.get("status") == "success" and params.get("apk_name") == "Test_App.apk"
              and params.get("ui") == "classic" and params.get("visible_icon") is True
              and params.get("icon") is False and params.get("token_set") is False
              and job.get("output_name") == "Test_App.apk",
              (job.get("status"), params))
        sidecar = os.path.join(builds_out, "Test_App.json")
        if os.path.isfile(sidecar):
            with open(sidecar, "r", encoding="utf-8") as fh:
                args_info = json.load(fh)
            argv = args_info.get("argv", [])
            check("options classique : --ui classic + --icon, sans icone ni token",
                  "--icon" in argv and "--app-icon" not in argv
                  and not any(a.startswith("--token") for a in argv)
                  and args_info.get("ui") == "classic"
                  and args_info.get("app_name") == "Test App", args_info)
        else:
            check("options classique : --ui classic + --icon, sans icone ni token",
                  False, sidecar)

        before_fail_id = (data.get("job") or {}).get("id")
        status, _h, data, _r = request(base, "POST", "/api/build/start",
                                       body={"ip": "10.9.9.9", "port": 3389, "ui": "classic"})
        check("lancement build en echec", status == 200 and data.get("ok") is True,
              (status, data))
        data = wait_build_done(base)
        job = data.get("job") or {}
        check("build en echec signale proprement",
              job.get("status") == "error" and job.get("exit_code") == 2
              and job.get("error") and job.get("output_url") == ""
              and job.get("id") != before_fail_id
              and "stub build failure" in job.get("log", "")
              and data.get("building") is False,
              (job.get("status"), job.get("exit_code"), job.get("error"),
               job.get("log", "")[-200:]))

        from web_console import BuildManager
        legacy_root = os.path.join(tmp_dir, "legacy_root")
        os.makedirs(os.path.join(legacy_root, "Compiled_apk", "smali", "com", "example",
                                 "reverseshell2"), exist_ok=True)
        with open(os.path.join(legacy_root, "Compiled_apk", "smali", "com", "example",
                               "reverseshell2", "config.smali"), "w", encoding="utf-8") as fh:
            fh.write("dummy\n")
        legacy_bm = BuildManager(legacy_root, builds_dir=os.path.join(tmp_dir, "legacy_builds"))
        leg_avail = legacy_bm.availability()
        check("Compiled_apk detecte : build Gradle requis",
              leg_avail.get("legacy") is True and leg_avail.get("supported") is False, leg_avail)

        # --- activation / desactivation manuelle du token serveur -----------
        status, _h, data, _r = request(base, "POST", "/api/tokens/activate",
                                       body={"token": "token-manuel-42"})
        check("activation manuelle token -> serveur + .env + historique",
              status == 200 and data.get("ok") is True
              and data.get("active_token") == "token-manuel-42"
              and getattr(control, "auth_token", None) == "token-manuel-42"
              and env_token_value(env_path) == "token-manuel-42",
              (status, data, env_token_value(env_path), getattr(control, "auth_token", None)))
        status, _h, data, _r = request(base, "GET", "/api/tokens")
        check("token active ajoute a l'historique",
              any(t.get("token") == "token-manuel-42" and t.get("uses") == 0
                  for t in (data or {}).get("tokens", [])), data)
        status, _h, data, _r = request(base, "POST", "/api/tokens/activate",
                                       body={"token": "   "})
        check("activation token vide refusee -> 400", status == 400, status)
        status, _h, data, _r = request(base, "POST", "/api/tokens/activate",
                                       body={"token": "abc\ndef"})
        check("activation token invalide refusee -> 400", status == 400, status)
        status, _h, data, _r = request(base, "POST", "/api/tokens/clear", body={})
        check("desactivation token serveur -> .env + serveur vides",
              status == 200 and data.get("ok") is True
              and data.get("active_token") == ""
              and getattr(control, "auth_token", None) is None
              and env_token_value(env_path) == "",
              (status, data, getattr(control, "auth_token", None), env_token_value(env_path)))
        status, _h, data, _r = request(base, "GET", "/api/tokens")
        check("token actif vide apres desactivation",
              data.get("active_token") == "", data.get("active_token"))

        # --- 7ter. bot Telegram supervise ----------------------------------
        print("\n== Bot Telegram supervise ==")
        status, _h, data, _r = request(base, "GET", "/api/bot/state")
        check("etat bot : superviseur disponible",
              status == 200 and data.get("ok") is True and data.get("available") is True
              and (data.get("status") or {}).get("running") is False
              and (data.get("status") or {}).get("status") == "stopped", data)
        status, _h, data, _r = request(base, "POST", "/api/bot/start", body={})
        check("demarrage bot Telegram via API",
              status == 200 and data.get("ok") is True, (status, data))
        marker_data = {}
        check("processus bot enfant lance",
              wait_until(lambda: os.path.isfile(bot_marker), timeout=4.0))
        if os.path.isfile(bot_marker):
            with open(bot_marker, "r", encoding="utf-8") as fh:
                marker_data = json.load(fh)
        check("bot enfant recoit le controle distant",
              marker_data.get("control_url") == "http://127.0.0.1:9999/remote"
              and marker_data.get("control_token") == "remote-secret"
              and marker_data.get("pid"), marker_data)
        data = wait_bot_state(base, lambda d: (d.get("status") or {}).get("running") is True
                              and "stub bot started" in ((d.get("status") or {}).get("log") or ""))
        st = data.get("status") or {}
        check("etat bot en marche + PID + journal",
              st.get("running") is True and st.get("status") == "running"
              and st.get("pid") == marker_data.get("pid")
              and "stub bot started" in st.get("log", ""), st)
        status2, _h, data2, _r = request(base, "POST", "/api/bot/start", body={})
        check("second demarrage bot refuse -> 409",
              status2 == 409 and data2.get("ok") is False, (status2, data2))
        status, _h, data, _r = request(base, "POST", "/api/bot/stop", body={})
        check("arret bot Telegram via API",
              status == 200 and data.get("ok") is True, (status, data))
        data = wait_bot_state(base, lambda d: (d.get("status") or {}).get("running") is False
                              and (d.get("status") or {}).get("status") == "stopped")
        check("bot arrete sans toucher au serveur",
              (data.get("status") or {}).get("running") is False
              and get_state(base).get("server", {}).get("running") is True, data.get("status"))
        status, _h, data, _r = request(base, "POST", "/api/bot/stop", body={})
        check("second arret bot refuse",
              data.get("ok") is False and status == 409, (status, data))
        status, _h, data, _r = request(base, "POST", "/api/bot/restart", body={})
        check("redemarrage bot Telegram via API",
              status == 200 and data.get("ok") is True, (status, data))
        data = wait_bot_state(base, lambda d: (d.get("status") or {}).get("running") is True)
        check("bot redemarre et serveur toujours en ligne",
              (data.get("status") or {}).get("running") is True
              and get_state(base).get("server", {}).get("running") is True, data.get("status"))
        request(base, "POST", "/api/bot/stop", body={})
        wait_bot_state(base, lambda d: (d.get("status") or {}).get("running") is False)

        with open(os.path.join(bot_root, ".env"), "a", encoding="utf-8") as fh:
            fh.write("BOT_STUB_EXIT_AFTER=0.15\n")
        status, _h, data, _r = request(base, "POST", "/api/bot/start", body={})
        check("lancement bot qui plante", data.get("ok") is True, data)
        data = wait_bot_state(base, lambda d: (d.get("status") or {}).get("status") == "error")
        st = data.get("status") or {}
        check("crash bot detecte (code 3, journal, serveur intact)",
              st.get("status") == "error" and st.get("running") is False
              and st.get("exit_code") == 3 and st.get("error")
              and "stub bot crash" in st.get("log", "")
              and get_state(base).get("server", {}).get("running") is True, st)
        with open(os.path.join(bot_root, ".env"), "w", encoding="utf-8") as fh:
            fh.write("TELEGRAM_BOT_TOKEN=123456:TEST\nTELEGRAM_ADMIN_IDS=42\n")
        check("serveur de commandes toujours actif apres crash bot",
              get_state(base).get("server", {}).get("running") is True)

        notoken_root = os.path.join(tmp_dir, "bot_root_notoken")
        os.makedirs(notoken_root, exist_ok=True)
        with open(os.path.join(notoken_root, ".env"), "w", encoding="utf-8") as fh:
            fh.write("TELEGRAM_BOT_TOKEN=\nTELEGRAM_ADMIN_IDS=42\n")
        with open(os.path.join(notoken_root, "ebolarat_bot.py"), "w", encoding="utf-8") as fh:
            fh.write(STUB_BOT_SCRIPT)
        sup2 = BotSupervisor(notoken_root, control_url="http://127.0.0.1:1",
                             control_token="x")
        ok2, msg2 = sup2.start()
        check("superviseur refuse bot sans TELEGRAM_BOT_TOKEN",
              ok2 is False and "TELEGRAM_BOT_TOKEN" in msg2, msg2)
        check("etat superviseur expose l'erreur de config",
              "TELEGRAM_BOT_TOKEN" in (sup2.state().get("error") or ""), sup2.state())

        direct_console = WebConsole(control, host="127.0.0.1", port=0, user="admin",
                                    password="secret", dumps_dir=dumps,
                                    project_root=build_root, builds_dir=builds_out)
        direct_console.start()
        direct_base = f"http://127.0.0.1:{direct_console.port}"
        try:
            status, _h, data, _r = request(direct_base, "GET", "/api/bot/state")
            check("mode integre : bot non supervisable",
                  status == 200 and data.get("available") is False and data.get("reason"), data)
            status, _h, data, _r = request(direct_base, "POST", "/api/bot/start", body={})
            check("mode integre : demarrage bot refuse -> 400",
                  status == 400 and data.get("ok") is False, (status, data))
        finally:
            direct_console.stop()

        # --- 7quater. controle distant du bot Telegram ---------------------
        print("\n== Controle distant (mode bot Telegram supervise) ==")
        c3 = FakeClient(port, "client-remote-1", "Remote Phone")
        clients.append(c3)
        c3.start()
        check("client distant authentifie",
              wait_until(lambda: any(s["client_id"] == "client-remote-1"
                                     for s in control.sessions())))
        state = wait_state(base, lambda s: any(
            x["client_id"] == "client-remote-1" for x in s.get("sessions", [])))
        sid3 = next(s["session_id"] for s in state["sessions"]
                    if s["client_id"] == "client-remote-1")

        bad_remote = RemoteServerControl(base, "mauvais-jeton", timeout=3.0)
        check("controle distant : mauvais jeton refuse", bad_remote.running is False)
        status, _h, _d, _r = request(base, "GET", "/api/control/status", auth=None)
        check("API controle sans jeton -> 403", status == 403, status)

        remote = RemoteServerControl(base, control_token, timeout=3.0)
        check("controle distant : serveur en ligne", remote.running is True)
        rstatus = remote.status()
        check("controle distant : status complet",
              rstatus.get("running") is True and rstatus.get("session_count") == 1
              and "pending_commands" in rstatus and "dumps_files" in rstatus, rstatus)
        rsessions = remote.sessions()
        check("controle distant : sessions (dicts)",
              isinstance(rsessions, list) and any(
                  isinstance(s, dict) and s.get("client_id") == "client-remote-1"
                  for s in rsessions), rsessions)
        ok3, rs = remote.select(sid3)
        check("controle distant : select renvoie une session",
              ok3 is True and getattr(rs, "session_id", None) == sid3
              and getattr(rs, "client_id", None) == "client-remote-1", rs)
        active = remote.active_session()
        check("controle distant : active_session",
              active is not None and active.session_id == sid3, active)
        ok3, msg3 = remote.label(sid3, "TelegramLab")
        check("controle distant : label", ok3 is True, msg3)
        active = remote.active_session()
        check("controle distant : describe avec label",
              remote.describe(active) == "TelegramLab (client-r)", remote.describe(active))
        check("controle distant : label dans sessions()",
              any(s.get("client_id") == "client-remote-1" and s.get("label") == "TelegramLab"
                  for s in remote.sessions()), remote.sessions())

        remote_events = []
        remote.add_listener(remote_events.append)
        remote.start_events()
        time.sleep(0.5)
        ok3, sent_res = remote.send("deviceInfo")
        check("controle distant : send actif renvoie une session",
              ok3 is True and getattr(sent_res, "session_id", None) == sid3, sent_res)
        got3 = c3.wait_payload("cmd", "deviceInfo")
        check("controle distant : client recoit la commande", got3, c3.received)
        c3.send_frame("deviceinfo", '{"model":"Remote Phone"}')
        check("controle distant : evenement response recu",
              wait_until(lambda: any(e.get("type") == "response"
                                     and e.get("action") == "deviceinfo"
                                     for e in remote_events), timeout=4.0),
              [(e.get("type"), e.get("action")) for e in remote_events])
        resp_ev = next((e for e in remote_events
                        if e.get("type") == "response" and e.get("action") == "deviceinfo"), {})
        resp_session = resp_ev.get("session")
        check("controle distant : evenement avec session decrite",
              resp_session is not None
              and getattr(resp_session, "client_id", None) == "client-remote-1"
              and remote.describe(resp_session) == "TelegramLab (client-r)"
              and "Remote Phone" in (resp_ev.get("text") or ""),
              (resp_session, resp_ev.get("text")))

        c3.send_frame("takepic-image", base64.b64encode(b"REMOTEJPG"))
        check("controle distant : evenement file_saved recu",
              wait_until(lambda: any(e.get("type") == "file_saved" for e in remote_events),
                         timeout=4.0),
              [(e.get("type"), e.get("file")) for e in remote_events])
        file_ev = next((e for e in remote_events if e.get("type") == "file_saved"), {})
        file_path = file_ev.get("path") or ""
        remote_file_bytes = b""
        if file_path and os.path.isfile(file_path):
            with open(file_path, "rb") as fh:
                remote_file_bytes = fh.read()
        check("controle distant : chemin fichier valide et accessible",
              bool(file_path) and os.path.isfile(file_path)
              and os.path.realpath(os.path.dirname(file_path)) == os.path.realpath(dumps)
              and remote_file_bytes == b"REMOTEJPG",
              (file_path, file_ev.get("file")))

        ok3, rsess = remote.send("shell")
        check("controle distant : send shell",
              ok3 is True and getattr(rsess, "session_id", None) == sid3, rsess)
        c3.wait_payload("cmd", "shell")
        c3.send_frame("shell", "----------Starting Shell----------\n")
        ok3, _rm = remote.send("ls /sdcard")
        check("controle distant : shell ligne", ok3 is True, _rm)
        c3.wait_payload("cmd", "ls /sdcard")
        c3.send_frame("shell-result", "fichier1\n")
        c3.send_frame("shell", "----------Exiting Shell----------")
        time.sleep(0.25)
        sent, total, msg3 = remote.broadcast("getIP")
        check("controle distant : broadcast",
              sent == 1 and total == 1 and "1/1" in msg3, (sent, total, msg3))
        c3.wait_payload("cmd", "getIP")
        c3.send_frame("getip", "Device Ip: 10.0.0.9\n")
        time.sleep(0.3)
        ok3, logs3 = remote.logs(None)
        check("controle distant : logs",
              ok3 is True and "getip" in logs3 and "shell-result" in logs3, logs3[-200:])
        resolved, rerr = remote.resolve(sid3)
        check("controle distant : resolve",
              resolved is not None and resolved.session_id == sid3 and rerr is None,
              (resolved, rerr))
        ok3, msg3 = remote.unlabel("TelegramLab")
        check("controle distant : unlabel", ok3 is True, msg3)
        ok3, msg3 = remote.disconnect(sid3)
        check("controle distant : disconnect", ok3 is True, msg3)
        check("controle distant : client deconnecte + evenement",
              wait_until(lambda: any(e.get("type") == "session_closed" for e in remote_events),
                         timeout=4.0), [e.get("type") for e in remote_events])
        remote.stop_events()
        check("controle distant : serveur stop/start",
              remote.stop()[0] is True and remote.running is False
              and remote.start()[0] is True and remote.running is True)
        check("controle distant : serveur toujours en ligne apres tests",
              get_state(base).get("server", {}).get("running") is True)

        # --- 7quinquies. reconnexions + diagnostic client ------------------
        print("\n== Reconnexions et diagnostic client ==")
        diag1 = ("lastClose=aucun_age=-1s_locks=cpu=1,wifi=1_svc=1/0_pid=111_"
                 "imp=125_batt=1_idle=0_scr=1")
        c4 = FakeClient(port, "client-diag-1", "Diag Phone", diag=diag1)
        clients.append(c4)
        c4.start()
        check("client diag connecte",
              wait_until(lambda: any(s["client_id"] == "client-diag-1"
                                     for s in control.sessions())))
        state = wait_state(base, lambda st: any(
            s["client_id"] == "client-diag-1" for s in st.get("sessions", [])))
        s4 = next((s for s in state.get("sessions", [])
                   if s["client_id"] == "client-diag-1"), {})
        check("diag expose dans /api/state",
              "locks=cpu=1,wifi=1" in (s4.get("diag") or "")
              and s4.get("reconnects") == 0, s4)
        c4.send_frame("bye", "Goodbye\n")
        c4.close()
        check("client diag deconnecte",
              wait_until(lambda: not any(s["client_id"] == "client-diag-1"
                                         for s in control.sessions())))
        time.sleep(0.2)
        before_diag = last_event_id(base)
        diag2 = ("lastClose=socket:SocketException:Software_caused_connection_abort_"
                 "age=0s_locks=cpu=1,wifi=1_svc=1/0_pid=111_imp=125_batt=1_idle=1_scr=0")
        c5 = FakeClient(port, "client-diag-1", "Diag Phone", diag=diag2)
        clients.append(c5)
        c5.start()
        state = wait_state(base, lambda st: any(
            s["client_id"] == "client-diag-1" and s.get("reconnects") == 1
            for s in st.get("sessions", [])))
        s5 = next((s for s in state.get("sessions", [])
                   if s["client_id"] == "client-diag-1"), {})
        check("compteur de reconnexion et cause",
              s5.get("reconnects") == 1
              and s5.get("last_close_reason")
              == "socket:SocketException:Software_caused_connection_abort"
              and "idle=1" in (s5.get("diag") or ""), s5)
        events = wait_events(
            base, before_diag,
            lambda evs: any(e.get("type") == "session_authenticated"
                            and e.get("reconnect_count") == 1 for e in evs))
        auth_ev = next((e for e in events
                        if e.get("type") == "session_authenticated"
                        and e.get("client_id") == "client-diag-1"), {})
        check("evenement authenticated marque reconnexion + cause",
              auth_ev.get("reconnect_count") == 1
              and auth_ev.get("last_close_reason")
              == "socket:SocketException:Software_caused_connection_abort",
              auth_ev)
        c5.close()
        wait_until(lambda: not any(s["client_id"] == "client-diag-1"
                                   for s in control.sessions()))

        # --- 8. arret / redemarrage de la console --------------------------
        print("\n== Cycle de vie console ==")
        console.stop()
        check("console arretee", console.running is False)
        console.stop()
        check("stop idempotent", console.running is False)
        unreachable = False
        try:
            request(base, "GET", "/api/state")
        except (urllib.error.URLError, ConnectionError, OSError):
            unreachable = True
        check("console arretee ne repond plus", unreachable)
        console.start()
        status, _h, data, _r = request(base, "GET", "/api/state")
        check("console relancee repond", status == 200 and data.get("ok") is True, status)

        # --- 9. integration ebolarat_bot (optionnelle) ---------------------
        print("\n== Integration bot (load_config) ==")
        try:
            import ebolarat_bot as eb
        except Exception as exc:  # telegram absent de cet environnement
            print(f"  [SKIP] ebolarat_bot non importable ({exc.__class__.__name__}: {exc})")
        else:
            cfg_default = eb.BotConfig(token="x", admin_ids={1}, notify_chat_ids=set())
            check("BotConfig : web desactive par defaut",
                  cfg_default.web_enabled is False and cfg_default.web_host == "127.0.0.1"
                  and cfg_default.web_port == 8080 and cfg_default.web_user == "admin"
                  and cfg_default.web_password == "", cfg_default)
            saved_env = {}
            keys = ["TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_IDS", "WEB_ENABLED",
                    "WEB_HOST", "WEB_PORT", "WEB_USER", "WEB_PASSWORD",
                    "EBOLARAT_CONTROL_URL", "EBOLARAT_CONTROL_TOKEN"]
            for key in keys:
                saved_env[key] = os.environ.get(key)
            try:
                os.environ["TELEGRAM_BOT_TOKEN"] = "x"
                os.environ["TELEGRAM_ADMIN_IDS"] = "1"
                os.environ["WEB_ENABLED"] = "1"
                os.environ["WEB_HOST"] = "127.0.0.1"
                os.environ["WEB_PORT"] = "8099"
                os.environ["WEB_USER"] = "boss"
                os.environ["WEB_PASSWORD"] = "motdepasse"
                cfg = eb.load_config()
                check("load_config lit les variables WEB_*",
                      cfg.web_enabled is True and cfg.web_port == 8099
                      and cfg.web_host == "127.0.0.1" and cfg.web_user == "boss"
                      and cfg.web_password == "motdepasse", cfg.web_enabled)
                os.environ["WEB_PASSWORD"] = ""
                refused = False
                try:
                    eb.load_config()
                except ValueError as exc:
                    refused = "WEB_PASSWORD" in str(exc)
                check("load_config refuse WEB_ENABLED=1 sans mot de passe", refused)
                os.environ["WEB_ENABLED"] = "0"
                os.environ["WEB_PASSWORD"] = ""
                cfg_off = eb.load_config()
                check("load_config : WEB_ENABLED=0 sans mot de passe accepte",
                      cfg_off.web_enabled is False)
                os.environ["WEB_ENABLED"] = "1"
                os.environ["WEB_PORT"] = "70000"
                os.environ["WEB_PASSWORD"] = "motdepasse"
                refused = False
                try:
                    eb.load_config()
                except ValueError as exc:
                    refused = "WEB_PORT" in str(exc)
                check("load_config refuse WEB_PORT invalide", refused)

                # Mode controle distant (bot lance par le superviseur web)
                os.environ["WEB_ENABLED"] = "0"
                os.environ["WEB_PORT"] = "8080"
                os.environ["WEB_PASSWORD"] = ""
                os.environ["EBOLARAT_CONTROL_URL"] = "http://127.0.0.1:8099/"
                os.environ["EBOLARAT_CONTROL_TOKEN"] = "jeton-test"
                cfg_remote = eb.load_config()
                check("load_config lit le mode controle distant",
                      cfg_remote.control_url == "http://127.0.0.1:8099"
                      and cfg_remote.control_token == "jeton-test", cfg_remote.control_url)
                bot_remote = eb.EbolaBot(cfg_remote)
                check("EbolaBot bascule en controle distant",
                      bot_remote.remote_mode is True
                      and isinstance(bot_remote.control, RemoteServerControl),
                      type(bot_remote.control).__name__)
                os.environ["EBOLARAT_CONTROL_TOKEN"] = ""
                refused = False
                try:
                    eb.load_config()
                except ValueError as exc:
                    refused = "EBOLARAT_CONTROL_TOKEN" in str(exc)
                check("load_config exige le jeton avec l'URL de controle", refused)
            finally:
                for key, value in saved_env.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value

    finally:
        for client in clients:
            try:
                client.close()
            except Exception:
                pass
        if console is not None:
            try:
                console.stop()
            except Exception:
                pass
        if control is not None:
            try:
                control.stop()
            except Exception:
                pass
        ms.DUMP_DIR = old_dump
        if old_marker_env is None:
            os.environ.pop("BOT_STUB_MARKER", None)
        else:
            os.environ["BOT_STUB_MARKER"] = old_marker_env
        shutil.rmtree(tmp_dir, ignore_errors=True)

    passed = sum(1 for _, ok in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n=== RESULTAT WEB CONSOLE : {passed}/{total} tests passes ===")
    if passed != total:
        print("Echecs :", [name for name, ok in RESULTS if not ok])
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
