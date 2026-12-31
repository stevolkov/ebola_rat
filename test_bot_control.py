#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
Tests de la couche de pilotage Telegram (sans reseau Telegram) :
  - ServerControl : start/stop/restart, sessions, selection, envoi, labels,
    logs, broadcast, evenements (reponse client, fichier reassemble) ;
  - media_splitter : decoupage binaire, reassemblage, plan Telegram ;
  - ebolarat_bot : helpers d'affichage et tailles des callback_data (< 64 octets).

Usage : python test_bot_control.py
"""

import base64
import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time

import multiclient_server as ms
import media_splitter as splitter
from telegram_control import ServerControl

RESULTS = []


def check(name, cond, detail=""):
    ok = bool(cond)
    RESULTS.append((name, ok))
    print(("  [PASS] " if ok else "  [FAIL] ") + name
          + ((" -> " + str(detail)) if (detail and not ok) else ""))
    return ok


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait_until(pred, timeout=5.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


class FakeClient:
    def __init__(self, port, device_id, model):
        self.device_id = device_id
        self.model = model
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.received = []
        self.lock = threading.Lock()
        self._stop = False
        self._thread = threading.Thread(target=self._read_loop, daemon=True)

    def start(self):
        self._thread.start()
        self.send_frame("hello", json.dumps({
            "clientId": self.device_id,
            "info": {"model": self.model, "sdk": "34", "manufacturer": "Fake"},
        }).encode())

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
                elif action == "cmd":
                    self.send_frame("deviceinfo", "reply-" + self.device_id + ":" + text)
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

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except Exception:
            pass


def test_server_control():
    print("\n== ServerControl / evenements ==")
    old_dump = ms.DUMP_DIR
    tmp_dump = tempfile.mkdtemp(prefix="ebola_test_bot_")
    ms.DUMP_DIR = tmp_dump
    port = free_port()
    control = ServerControl(host="127.0.0.1", port=port, auth_token=None)
    events = []
    lock = threading.Lock()

    def on_event(event):
        with lock:
            events.append(event)

    control.add_listener(on_event)
    try:
        ok, msg = control.start()
        check("demarrage serveur", ok and control.running, msg)
        check("statut serveur", control.status()["running"] and control.status()["port"] == port)
        check("statut expose les commandes en attente",
              control.status().get("pending_commands") == 0, control.status())
        st0 = control.status()
        check("statut expose occupation Dumps et disque libre",
              "dumps_files" in st0 and "dumps_size_bytes" in st0
              and "disk_free_bytes" in st0, st0)

        c1 = FakeClient(port, "botclient1", "FakePhone")
        c1.start()
        check("evenement session_authenticated recu",
              wait_until(lambda: any(e.get("type") == "session_authenticated" for e in events)))
        check("session visible", wait_until(lambda: len(control.sessions()) == 1))
        s = control.sessions()[0]
        check("snapshot session", s["client_id"] == "botclient1" and s["model"] == "FakePhone")
        sid = s["session_id"]

        ok, res = control.select(sid[:8])
        check("selection par prefixe", ok and control.active_session() is not None)
        ok, res = control.send("deviceInfo")
        check("envoi commande terminal actif", ok)
        got = c1.wait_for("cmd")
        check("client a recu la commande", got and got[-1] == "deviceInfo", got)
        check("reponse client remontee en evenement", wait_until(
            lambda: any(e.get("type") == "response" and "reply-botclient1:deviceInfo" in e.get("text", "")
                        for e in events)))

        ok, msg = control.label(sid[:8], "testlabel")
        check("label", ok and "testlabel" in str(msg), msg)
        check("label visible dans describe", "testlabel" in control.describe(control.active_session()))
        ok, logs = control.logs()
        check("logs contiennent la reponse", ok and "reply-botclient1:deviceInfo" in logs)

        c2 = FakeClient(port, "botclient2", "Fake2")
        c2.start()
        check("deuxieme client connecte", wait_until(
            lambda: len(control.sessions()) == 2
            and all(s["state"] == "ACTIVE" for s in control.sessions())))
        sent, total, msg = control.broadcast("getIP")
        check("broadcast 2/2", sent == 2 and total == 2, msg)
        check("broadcast recu par les 2", len(c1.wait_for("cmd", 2)) >= 2 and len(c2.wait_for("cmd")) >= 1)

        # fichier en morceaux -> reassemblage + evenement file_saved
        data = os.urandom(250000)
        chunk = 100000
        total_chunks = (len(data) + chunk - 1) // chunk
        for i in range(total_chunks):
            part = data[i * chunk:(i + 1) * chunk]
            body = json.dumps({
                "id": "evtfile1", "kind": "Video", "ext": ".mp4",
                "index": i, "total": total_chunks,
                "data": base64.b64encode(part).decode(),
            }).encode()
            c1.send_frame("file-chunk", body)
        ok_evt = wait_until(lambda: any(e.get("type") == "file_saved" for e in events), timeout=5)
        check("evenement file_saved recu", ok_evt)
        fe = [e for e in events if e.get("type") == "file_saved"]
        if fe:
            path = fe[-1]["path"]
            check("fichier reassemble identique",
                  os.path.isfile(path) and open(path, "rb").read() == data)
            check("kind/size evenement", fe[-1]["kind"] == "Video" and fe[-1]["size"] == len(data))

        # stop / restart
        ok, msg = control.stop()
        check("arret serveur", ok and not control.running, msg)
        check("sessions vides apres arret", len(control.sessions()) == 0)
        ok, msg = control.start()
        check("redemarrage serveur sur le meme port", ok and control.running, msg)
        c3 = FakeClient(port, "botclient3", "AfterRestart")
        c3.start()
        check("client accepte apres redemarrage", wait_until(lambda: len(control.sessions()) == 1))
        ok, msg = control.restart()
        check("restart", ok and control.running, msg)
        c1.close()
        c2.close()
        c3.close()
        control.stop()
    finally:
        try:
            if control.running:
                control.stop()
        except Exception:
            pass
        ms.DUMP_DIR = old_dump
        shutil.rmtree(tmp_dump, ignore_errors=True)


def test_media_splitter():
    print("\n== media_splitter ==")
    tmp = tempfile.mkdtemp(prefix="ebola_split_test_")
    try:
        src = os.path.join(tmp, "video.mp4")
        data = os.urandom(2500)
        with open(src, "wb") as f:
            f.write(data)
        plan = splitter.prepare_for_telegram(src, max_bytes=1000, prefer_ffmpeg=False)
        check("fichier decoupe en 3 parties", plan["split"] and plan["total_parts"] == 3, plan)
        check("parties <= max_bytes", all(os.path.getsize(p) <= 1000 for p in plan["parts"]))
        joined = b"".join(open(p, "rb").read() for p in plan["parts"])
        check("reassemblage binaire identique", joined == data)
        check("hint non vide", bool(splitter.reassembly_hint(plan["parts"], "video.mp4")))
        splitter.cleanup_plan(plan)
        check("dossier temporaire nettoye", not os.path.isdir(plan["workdir"]))
        check("fichier original conserve", os.path.isfile(src))

        small = os.path.join(tmp, "small.jpg")
        with open(small, "wb") as f:
            f.write(b"x" * 100)
        plan2 = splitter.prepare_for_telegram(small, max_bytes=1000, prefer_ffmpeg=False)
        check("petit fichier non copie", not plan2["split"] and plan2["parts"] == [small])
        splitter.cleanup_plan(plan2)
        check("petit fichier toujours la", os.path.isfile(small))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_bot_helpers():
    print("\n== helpers ebolarat_bot ==")
    try:
        import ebolarat_bot as eb
    except Exception as e:
        check("import ebolarat_bot", False, e)
        return
    check("split_message decoupe", len(eb.split_message("a\n" * 3000, limit=100)) > 1)
    check("format_size", eb.format_size(1536).endswith("Ko"))
    check("ffmpeg_available retourne un booleen", isinstance(splitter.ffmpeg_available(), bool))
    cfg = eb.BotConfig(token="x", admin_ids={1}, notify_chat_ids=set(), state_file=PathTemp())
    bot = eb.EbolaBot(cfg)
    # clefs de callback courtes (limite Telegram 64 octets)
    sample_sessions = [{
        "index": 1, "session": None, "session_id": "12345678-aaaa-bbbb-cccc-1234567890ab",
        "client_id": "clientid-long-123456", "label": "salon", "model": "itel A632WM",
        "state": "ACTIVE", "alive": True, "is_active": True, "addr": "1.2.3.4:5",
        "connected_at": 0, "last_activity": 0,
    }]
    orig_sessions = bot.control.sessions
    orig_active = bot.control.active_session
    orig_running = bot.control._running
    try:
        bot.control.sessions = lambda: sample_sessions
        bot.control.active_session = lambda: None
        bot.control._running = True
        keyboards = [bot.kb_main(), bot.kb_sessions(), bot.kb_commands(), bot.kb_info(),
                     bot.kb_comms(), bot.kb_audio(), bot.kb_photo(), bot.kb_video(),
                     bot.kb_shell(), bot.kb_server(), bot.kb_confirm("confirm:bye_yes")]
        too_long = []
        with_emoji = []
        emoji_chars = set("📱⚙📡🔄📜ℹ📍✉📞📋🖼📸🎥🎤📳🐚❌⬅✅🔴🟢▶⏹⚠📤🏷")
        for kb in keyboards:
            for row in kb.inline_keyboard:
                for btn in row:
                    if btn.callback_data and len(btn.callback_data.encode("utf-8")) > 64:
                        too_long.append(btn.callback_data)
                    if any(ch in emoji_chars for ch in (btn.text or "")):
                        with_emoji.append(btn.text)
        check("callback_data <= 64 octets", not too_long, too_long)
        check("aucun emoji dans les boutons", not with_emoji, with_emoji)
        check("tous les boutons de commande connus",
              all(k in eb.CLIENT_COMMANDS for k in
                  ("devinfo", "getip", "sms_in", "screenshot", "shell_quit")))
        check("libelles de commande lisibles",
              "Photo" in eb.EbolaBot.describe_command("takepic 1")
              and "Démarrage vidéo" in eb.EbolaBot.describe_command("startVideo 1"))
        check("commande notifications exposee",
              eb.CLIENT_COMMANDS.get("notifs") == "getNotifications"
              and "Notifications" in eb.EbolaBot.describe_command("getNotifications")
              and eb.ACTION_LABELS.get("getnotifications-data") == "Notifications")
        comms_callbacks = [b.callback_data for row in bot.kb_comms().inline_keyboard
                           for b in row]
        check("bouton Notifications dans Messages et appels",
              "cmd:notifs" in comms_callbacks)
        orig_send = bot.control.send
        orig_status = bot.control.status
        try:
            bot.control.send = lambda cmd: (True, "Commande mise en attente")
            ok_q, msg_q, kb_q = bot.send_command_to_active("getNotifications")
            check("commande mise en attente affichee",
                  ok_q and "attente" in msg_q and kb_q is None, msg_q)
            bot.control.status = lambda: {
                "running": True, "host": "0.0.0.0", "port": 3389,
                "last_error": "", "session_count": 0, "pending_commands": 3,
                "dumps_files": 2, "dumps_size_bytes": 2048,
                "disk_free_bytes": 10 * 1024 * 1024, "active": None,
            }
            txt_status = bot.server_status_text()
            check("statut affiche le nombre de commandes en attente",
                  "Commandes en attente : 3" in txt_status, txt_status)
            check("statut affiche Dumps, disque et ffmpeg",
                  "Fichiers Dumps : 2" in txt_status
                  and "Espace disque libre" in txt_status
                  and "ffmpeg" in txt_status, txt_status)
        finally:
            bot.control.send = orig_send
            bot.control.status = orig_status
    finally:
        bot.control.sessions = orig_sessions
        bot.control.active_session = orig_active
        bot.control._running = orig_running


def test_bot_async_events():
    print("\n== ebolarat_bot evenements async (Telegram mocke) ==")
    try:
        import asyncio
        from types import SimpleNamespace
        import ebolarat_bot as eb
    except Exception as e:
        check("import ebolarat_bot async", False, e)
        return

    sent = []

    edited = []
    locations = []

    class FakeTelegramBot:
        async def send_message(self, **kwargs):
            sent.append(("msg", kwargs.get("chat_id"), kwargs.get("text")))

        async def send_location(self, **kwargs):
            locations.append((kwargs.get("chat_id"), kwargs.get("latitude"), kwargs.get("longitude")))
            return True

        async def edit_message_text(self, **kwargs):
            edited.append((kwargs.get("chat_id"), kwargs.get("message_id"), kwargs.get("text")))
            return True

    async def scenario():
        tmp_state = os.path.join(tempfile.gettempdir(), f"ebola_bot_state_test_{os.getpid()}.json")
        try:
            os.remove(tmp_state)
        except OSError:
            pass
        cfg = eb.BotConfig(token="x", admin_ids={1}, notify_chat_ids={42},
                           state_file=__import__("pathlib").Path(tmp_state),
                           max_upload_bytes=100)
        bot = eb.EbolaBot(cfg)
        bot.app = SimpleNamespace(bot=FakeTelegramBot())
        bot.loop = asyncio.get_running_loop()
        bot.queue = asyncio.Queue()

        class FakeSession:
            session_id = "12345678-aaaa-bbbb-cccc-1234567890ab"
            client_id = "clientid-123456"
            device_info = {"model": "FakePhone"}
            addr = ("1.2.3.4", 1234)

        await bot.handle_event({"type": "response", "session": FakeSession(),
                                "action": "deviceinfo", "text": "hello from client"})
        check("reponse texte envoyee au chat notifie",
              any(cid == 42 and "hello from client" in (txt or "") for _, cid, txt in sent))

        sent.clear()
        await bot.handle_event({"type": "response", "session": FakeSession(),
                                "action": "getlocation-result",
                                "text": "Localisation (position fraiche)\nLatitude : 3.848\nLongitude : 11.5021"})
        check("position envoyee comme epingle Telegram",
              locations and locations[-1] == (42, 3.848, 11.5021), locations)
        sent.clear()
        await bot.handle_event({"type": "pending_commands_flushed",
                                "session": FakeSession(), "count": 2})
        check("livraison de commandes en attente notifiee",
              any(cid == 42 and "2 commande(s)" in (txt or "") for _, cid, txt in sent),
              sent)
        sent.clear()
        tmp = tempfile.mkdtemp(prefix="ebola_bot_evt_")
        try:
            p = os.path.join(tmp, "Screenshot_test.png")
            with open(p, "wb") as f:
                f.write(b"PNGDATA" * 10)
            files = []

            async def fake_send_file(chat_id, path, kind, playable, caption, split=False):
                files.append((chat_id, path, kind, playable, caption, split))

            bot.send_file_to_chat = fake_send_file
            await bot.handle_event({"type": "file_saved", "session": FakeSession(),
                                    "kind": "Screenshot", "path": p, "size": 70})
            check("fichier envoye au chat notifie",
                  len(files) == 1 and files[0][0] == 42 and files[0][2] == "Screenshot", files)

            files.clear()
            big = os.path.join(tmp, "Video_big.mp4")
            with open(big, "wb") as f:
                f.write(b"x" * 250)
            await bot.handle_event({"type": "file_saved", "session": FakeSession(),
                                    "kind": "Video", "path": big, "size": 250})
            check("gros fichier decoupe en 3 parties envoyees",
                  len(files) == 3 and all(f[5] for f in files), files)
            check("legende de reassemblage presente",
                  any("concat" in (f[4] or "").lower() for f in files))

            # flux boutons camera : clic direct + prompt separe sans renvoyer le menu
            calls = []
            replies = []
            session = FakeSession()

            def fake_send(command, ref=None):
                calls.append(command)
                return True, session

            bot.control._running = True
            bot.control.active_session = lambda: session
            bot.control.send = fake_send

            class Sent:
                chat_id = 42
                message_id = 99

            class FakeMessage:
                chat_id = 42

                async def reply_text(self, text, reply_markup=None, **kw):
                    replies.append((text, reply_markup))
                    return Sent()

            class FakeQuery:
                def __init__(self, data):
                    self.data = data
                    self.message = FakeMessage()
                    self.from_user = SimpleNamespace(id=1)

                async def answer(self, *a, **k):
                    return True

                async def edit_message_text(self, *a, **k):
                    return True

            await bot.handle_callback(FakeQuery(""), "takepic:1")
            check("bouton camera lance directement takepic 1", calls and calls[-1] == "takepic 1", calls)
            check("confirmation photo sans renvoyer le menu",
                  replies and "Photo (caméra 1)" in replies[-1][0], replies)

            calls.clear()
            replies.clear()
            await bot.handle_callback(FakeQuery(""), "prompt:takepic")
            check("prompt photo envoye sans ecraser le menu",
                  replies and "numéro de la caméra" in replies[-1][0].lower() and not edited)
            check("saisie en attente enregistree", (42, 1) in bot.pending, bot.pending)
            edited.clear()

            class FakeUpdate:
                effective_chat = SimpleNamespace(id=42)
                effective_user = SimpleNamespace(id=1)
                message = SimpleNamespace(text="1", reply_text=FakeMessage().reply_text)

            await bot.on_text(FakeUpdate(), None)
            check("saisie '1' envoie takepic 1", calls and calls[-1] == "takepic 1", calls)
            check("confirmation remplace le message de saisie",
                  edited and "Photo (caméra 1)" in edited[-1][2], edited)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            try:
                os.remove(tmp_state)
            except OSError:
                pass

    asyncio.run(scenario())


def PathTemp():
    import pathlib
    return pathlib.Path(tempfile.gettempdir()) / "ebola_bot_state_test.json"


def main():
    test_server_control()
    test_media_splitter()
    test_bot_helpers()
    test_bot_async_events()
    passed = sum(1 for _, ok in RESULTS if ok)
    total = len(RESULTS)
    if passed != total:
        print("\nEchecs :", [name for name, ok in RESULTS if not ok])
    print(f"\n=== RESULTAT BOT : {passed}/{total} tests passes ===")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
