#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
Test d'integration du serveur multiclient avec 3 clients simules.

Lance un MultiClientServer sur un port libre, connecte 3 faux clients (A, B, C),
verifie :
  - 3 connexions simultanees
  - handshake + info appareil
  - routage isole : une commande au terminal actif n'est recue que par lui
  - reponse du client -> historique de la bonne session
  - deconnexion de B n'affecte pas A et C
  - reconnexion de B -> nouvelle session, A et C inchanges

Usage : python test_multiclient.py
Sortie : PASS/FAIL par etape + code de sortie 0 si tout passe.
"""

import os
import sys
import json
import glob
import time
import random
import shutil
import base64
import socket
import struct
import tempfile
import threading

# Ne pas laisser un token d'environnement perturber le test
os.environ.pop("EBOLARAT_TOKEN", None)
os.environ.pop("EBOLARAT_IDLE_TIMEOUT", None)

import multiclient_server as ms

RESULTS = []


def check(name, cond, detail=""):
    ok = bool(cond)
    RESULTS.append((name, ok))
    print(("  [PASS] " if ok else "  [FAIL] ") + name + ((" -> " + detail) if (detail and not ok) else ""))
    return ok


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class FakeClient:
    """Client de test qui parle le protocole frame et repond automatiquement aux 'cmd'."""

    def __init__(self, port, device_id, model):
        self.device_id = device_id
        self.model = model
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.received = []          # liste de (action, payload_str)
        self.lock = threading.Lock()
        self._stop = False
        self._thread = None
        self.auto_reply = True

    def start(self):
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()
        self.send_frame("hello", json.dumps({
            "clientId": self.device_id,
            "action": "hello",
            "info": {"model": self.model, "sdk": "99", "manufacturer": "Fake"},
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
                if action == "ping" and self.auto_reply:
                    # [FIX] heartbeat : repondre pong au serveur
                    self.send_frame("pong", "")
                elif action == "cmd" and self.auto_reply:
                    # Reponse automatique propre au device (permet de tester l'isolation)
                    self.send_frame("deviceinfo", "reply-from-" + self.device_id)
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

    def count_action(self, action):
        with self.lock:
            return sum(1 for (a, _) in self.received if a == action)

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except Exception:
            pass


def wait_until(pred, timeout=5.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


class ReconnectingFakeClient:
    """Faux client avec boucle de reconnexion auto (simule le TcpClient Android)."""

    def __init__(self, port, device_id, model):
        self.port = port
        self.device_id = device_id
        self.model = model
        self.received = []
        self.lock = threading.Lock()
        self.sock = None
        self.connections = 0
        self._stop = False
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._thread.start()

    def _send(self, sock, action, payload=b""):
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
        sock.sendall(struct.pack("!I", len(hb)) + hb + payload)

    @staticmethod
    def _read_exact(sock, n):
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf

    def _connect_once(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=2)
        sock.settimeout(5.0)
        self.sock = sock
        self.connections += 1
        try:
            self._send(sock, "hello", json.dumps({
                "clientId": self.device_id,
                "action": "hello",
                "info": {"model": self.model, "sdk": "99", "manufacturer": "Fake"},
            }))
            while not self._stop:
                lb = self._read_exact(sock, 4)
                if lb is None:
                    break
                hl = struct.unpack("!I", lb)[0]
                hb = self._read_exact(sock, hl)
                if hb is None:
                    break
                header = json.loads(hb.decode("utf-8"))
                pl = header.get("payloadLength", 0)
                payload = self._read_exact(sock, pl) if pl > 0 else b""
                if payload is None:
                    break
                action = header.get("action", "")
                text = payload.decode("utf-8", "ignore")
                with self.lock:
                    self.received.append((action, text))
                if action == "ping":
                    self._send(sock, "pong", "")
                elif action == "cmd":
                    self._send(sock, "deviceinfo", "reply-from-" + self.device_id)
        finally:
            try:
                sock.close()
            except Exception:
                pass
            if self.sock is sock:
                self.sock = None

    def _loop(self):
        attempt = 0
        while not self._stop:
            try:
                self._connect_once()
                attempt = 0
            except Exception:
                pass
            if self._stop:
                break
            attempt += 1
            delay = min(1.0, 0.2 * (2 ** min(attempt, 3))) + random.random() * 0.1
            time.sleep(delay)

    def wait_for(self, action, count=1, timeout=5.0):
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
            if self.sock is not None:
                self.sock.close()
        except Exception:
            pass


def main():
    port = free_port()
    server = ms.MultiClientServer(host="127.0.0.1", port=port, auth_token=None)
    server.start()

    a = b = c = None
    b2 = None
    server2 = None
    extra_clients = []
    auto_clients = []
    try:
        # --- 1. Trois connexions simultanees ---
        print("\n[1] Connexion simultanee de 3 clients")
        a = FakeClient(port, "device-A", "ModelA")
        b = FakeClient(port, "device-B", "ModelB")
        c = FakeClient(port, "device-C", "ModelC")
        a.start(); b.start(); c.start()

        ok = wait_until(lambda: server.manager.count() == 3, 5.0)
        check("3 sessions actives dans SessionManager", ok,
              f"count={server.manager.count()}")

        # attendre que les 3 handshakes soient termines (mapping clientId pose)
        mapped = wait_until(
            lambda: all(server.manager.get_by_client(d) is not None
                        for d in ("device-A", "device-B", "device-C")), 5.0)
        # handshake : le sessionId a ete attribue et l'info appareil recuperee
        sess_a = server.manager.get_by_client("device-A")
        sess_b = server.manager.get_by_client("device-B")
        sess_c = server.manager.get_by_client("device-C")
        check("session A/B/C mappees par clientId",
              mapped and sess_a is not None and sess_b is not None and sess_c is not None)
        if not (sess_a and sess_b and sess_c):
            print("  [ABORT] Mapping clientId incomplet, arret du test.")
            return 1
        if sess_a:
            check("handshake: info modele recuperee depuis le payload hello",
                  sess_a.device_info.get("model") == "ModelA",
                  f"device_info={sess_a.device_info}")
        check("hello-ack recu par les clients",
              bool(a.wait_for("hello-ack")) and bool(b.wait_for("hello-ack")) and bool(c.wait_for("hello-ack")))

        # --- 1b. Selection active par prefixe (IDs tronques affiches par 'sessions') ---
        print("\n[1b] Selection active par prefixe d'identifiant")
        check("use par prefixe unique de sessionId",
              server.set_active_session(sess_a.session_id[:8]) and
              server.active_session is sess_a,
              f"active={getattr(server.active_session, 'session_id', None)}")
        check("prefixe de clientId ambigu rejete",
              not server.set_active_by_client("device-") and
              server.active_session is sess_a)
        check("use client par prefixe unique",
              server.set_active_by_client("device-B") and
              server.active_session is sess_b,
              f"active={getattr(server.active_session, 'client_id', None)}")
        check("use par sessionId complet",
              server.set_active_session(sess_a.session_id) and
              server.active_session is sess_a)
        check("use par numero #1 (sessions)",
              server.set_active_session("1") and server.active_session is sess_a)
        check("sessionId inconnu rejete", not server.set_active_session("deadbeef"))

        # --- 2. Routage isole vers A ---
        print("\n[2] Commande vers le terminal A uniquement")
        server.set_active_session(sess_a.session_id)
        server.send_to_active("deviceInfo")

        got_a = a.wait_for("cmd")
        time.sleep(0.4)
        check("A recoit la commande 'cmd'", len(got_a) == 1 and got_a[0].strip() == "deviceInfo",
              f"A={got_a}")
        check("B ne recoit rien", b.count_action("cmd") == 0, f"B={b.received}")
        check("C ne recoit rien", c.count_action("cmd") == 0, f"C={c.received}")

        # A a repondu automatiquement -> historique de A alimente, pas celui de B
        wait_until(lambda: len(sess_a.history) > 0, 3.0)
        time.sleep(0.2)
        check("reponse de A enregistree dans l'historique de A",
              any("reply-from-device-A" in h[2] for h in sess_a.history),
              f"historyA={list(sess_a.history)}")
        check("historique de B vide (isole)",
              len(sess_b.history) == 0, f"historyB={list(sess_b.history)}")

        # --- 2b. Reponse binaire screenshot-image sauvegardee dans Dumps/ ---
        print("\n[2b] Capture d'ecran (payload binaire screenshot-image)")
        old_dump_dir = ms.DUMP_DIR
        tmp_dump = tempfile.mkdtemp(prefix="ebola_dumps_")
        try:
            ms.DUMP_DIR = tmp_dump
            png_bytes = b"\x89PNG\r\n\x1a\n" + b"screenshot-test-payload"
            a.send_frame("screenshot-image", base64.b64encode(png_bytes).decode("ascii"))
            saved = wait_until(lambda: len(glob.glob(
                os.path.join(tmp_dump, "Screenshot_device-A_*.png"))) == 1, 3.0)
            paths = glob.glob(os.path.join(tmp_dump, "Screenshot_device-A_*.png"))
            check("screenshot-image sauvegarde dans Dumps/Screenshot_<client>_*.png",
                  saved and len(paths) == 1, f"paths={paths}")
            if paths:
                with open(paths[0], "rb") as f:
                    check("contenu PNG decode identique au payload envoye",
                          f.read() == png_bytes)
            check("entree screenshot-image dans l'historique de A",
                  wait_until(lambda: any(act == "screenshot-image"
                                         for (_, act, _) in sess_a.history), 2.0),
                  f"history={list(sess_a.history)}")
        finally:
            ms.DUMP_DIR = old_dump_dir
            shutil.rmtree(tmp_dump, ignore_errors=True)

        # --- 3. Bascule vers B ---
        print("\n[3] Bascule du terminal actif vers B")
        server.set_active_session(sess_b.session_id)
        server.send_to_active("getLocation")
        got_b = b.wait_for("cmd")
        time.sleep(0.4)
        check("B recoit 'getLocation'", len(got_b) == 1 and got_b[0].strip() == "getLocation", f"B={got_b}")
        check("A ne recoit pas la commande de B", a.count_action("cmd") == 1,
              f"A cmd count={a.count_action('cmd')}")
        check("C ne recoit pas la commande de B", c.count_action("cmd") == 0)

        # --- 4. Deconnexion de B sans impact sur A/C ---
        print("\n[4] Deconnexion de B")
        old_sess_b_id = sess_b.session_id
        b.close()
        settled = wait_until(lambda: server.manager.count() == 2 and
                             server.manager.get_by_client("device-B") is None, 5.0)
        check("B retiree du SessionManager", settled, f"count={server.manager.count()}")
        check("A toujours active", server.manager.get_by_client("device-A") is not None)
        check("C toujours active", server.manager.get_by_client("device-C") is not None)

        # A et C continuent de fonctionner
        server.set_active_session(sess_c.session_id)
        server.send_to_active("getIP")
        got_c = c.wait_for("cmd")
        time.sleep(0.3)
        check("C fonctionne encore apres deconnexion de B", len(got_c) == 1, f"C={got_c}")

        # --- 5. Reconnexion de B -> nouvelle session ---
        print("\n[5] Reconnexion de B")
        b2 = FakeClient(port, "device-B", "ModelB")
        b2.start()
        ok = wait_until(lambda: server.manager.count() == 3 and
                        server.manager.get_by_client("device-B") is not None, 5.0)
        check("B reconnectee (3 sessions)", ok, f"count={server.manager.count()}")
        new_sess_b = server.manager.get_by_client("device-B")
        check("nouvelle sessionId pour B",
              new_sess_b is not None and new_sess_b.session_id != old_sess_b_id,
              f"old={old_sess_b_id} new={new_sess_b.session_id if new_sess_b else None}")
        check("A et C inchanges apres reconnexion de B",
              server.manager.get_by_client("device-A") is sess_a and
              server.manager.get_by_client("device-C") is sess_c)

        # --- 6. Commande vers B2 ---
        if new_sess_b:
            server.set_active_session(new_sess_b.session_id)
            server.send_to_active("deviceInfo")
            got_b2 = b2.wait_for("cmd")
            time.sleep(0.3)
            check("B2 recoit sa commande",
                  len(got_b2) == 1 and got_b2[0].strip() == "deviceInfo", f"B2={got_b2}")
            check("A ne recoit rien de plus", a.count_action("cmd") == 1)
            check("C ne recoit rien de plus", c.count_action("cmd") == 1)

        # --- 7. Heartbeat ping/pong ---
        print("\n[7] Heartbeat ping/pong")
        ms.HEARTBEAT_INTERVAL = 0.5
        pings = a.wait_for("ping", 1, 4.0)
        check("le serveur envoie 'ping' aux sessions ACTIVE", len(pings) >= 1,
              f"pings={len(pings)}")
        baseline = sess_a.last_activity
        # le pong du client doit rafraichir last_activity (via la reception serveur)
        refreshed = wait_until(lambda: sess_a.last_activity > baseline, 3.0)
        check("le pong du client rafraichit last_activity", refreshed,
              f"baseline={baseline} now={sess_a.last_activity}")
        check("les pongs ne polluent pas l'historique/affichage",
              not any(act == "pong" for (_, act, _) in sess_a.history),
              f"history={list(sess_a.history)}")

        # --- 7b. Envoi direct, label et diffusion sans changer de terminal actif ---
        print("\n[7b] Envoi direct, labels et broadcast")
        d = FakeClient(port, "device-D", "ModelD")
        extra_clients.append(d)
        d.start()
        d_ok = wait_until(lambda: server.manager.get_by_client("device-D") is not None, 4.0)
        sess_d = server.manager.get_by_client("device-D") if d_ok else None
        check("session D creee pour les tests d'envoi direct", sess_d is not None)
        if sess_d is not None:
            server.set_active_session(sess_a.session_id)
            a_before = a.count_action("cmd")
            b_before = b.count_action("cmd")
            c_before = c.count_action("cmd")
            server.process_cli_command("@device-D deviceInfo")
            got_d = d.wait_for("cmd", 1, 3.0)
            time.sleep(0.2)
            check("envoi direct @ref : seul le client cible recoit la commande",
                  len(got_d) >= 1 and got_d[-1].strip() == "deviceInfo" and
                  a.count_action("cmd") == a_before and
                  b.count_action("cmd") == b_before and
                  c.count_action("cmd") == c_before,
                  f"D={got_d} A={a.count_action('cmd')} B={b.count_action('cmd')} C={c.count_action('cmd')}")
            wait_until(lambda: any("reply-from-device-D" in h[2] for h in sess_d.history), 3.0)
            check("reponse du client cible enregistree dans SON historique",
                  any("reply-from-device-D" in h[2] for h in sess_d.history),
                  f"historyD={list(sess_d.history)}")
            check("l'envoi direct ne change pas le terminal actif",
                  server.active_session is sess_a)
            check("label sur un client", server.set_label("device-D", "phoneD"))
            check("use via label",
                  server.set_active_session("phoneD") and server.active_session is sess_d)
            check("envoi direct via label sans changer l'actif",
                  server.set_active_session(sess_a.session_id) and
                  server.send_to_ref("phoneD", "getIP") and
                  server.active_session is sess_a)
            a_before = a.count_action("cmd")
            d_before = d.count_action("cmd")
            server.process_cli_command("all getIP")
            got_all = wait_until(
                lambda: a.count_action("cmd") > a_before and d.count_action("cmd") > d_before,
                3.0)
            check("broadcast 'all' atteint tous les clients actifs", got_all,
                  f"A={a.count_action('cmd')} D={d.count_action('cmd')}")
            check("broadcast ne change pas le terminal actif",
                  server.active_session is sess_a)

        # --- 8. Doublon frais -> hello-nack ; session zombie -> remplacee ---
        print("\n[8] Doublon frais vs session zombie")
        dup = FakeClient(port, "device-A", "DupA")
        extra_clients.append(dup)
        dup.start()
        nacks = dup.wait_for("hello-nack", 1, 3.0)
        check("doublon frais du meme clientId -> hello-nack", len(nacks) >= 1,
              f"received={dup.received}")
        check("la session d'origine n'est pas perturbee",
              server.manager.get_by_client("device-A") is sess_a and sess_a.is_alive())

        z = FakeClient(port, "device-Z", "Z")
        extra_clients.append(z)
        z.auto_reply = False  # ne repond pas aux pings -> session muette/zombie
        z.start()
        z_ok = wait_until(lambda: server.manager.get_by_client("device-Z") is not None, 4.0)
        sess_z = server.manager.get_by_client("device-Z") if z_ok else None
        check("session Z creee", sess_z is not None)
        if sess_z is not None:
            stale = time.time() - (ms.RECONNECT_GRACE + 30)
            sess_z.last_activity = stale
            time.sleep(1.3)  # au moins 2 intervalles de heartbeat : ping sans pong
            check("sans pong, last_activity ne bouge pas (ping n'est pas une activite)",
                  abs(sess_z.last_activity - stale) < 0.01 and
                  server.manager.get_by_client("device-Z") is sess_z,
                  f"last_activity={sess_z.last_activity} stale={stale}")
            z2 = FakeClient(port, "device-Z", "Z2")
            extra_clients.append(z2)
            z2.start()
            replaced = wait_until(
                lambda: (server.manager.get_by_client("device-Z") is not None and
                         server.manager.get_by_client("device-Z") is not sess_z), 4.0)
            new_sess_z = server.manager.get_by_client("device-Z")
            check("session zombie (> RECONNECT_GRACE) remplacee sans token",
                  replaced and new_sess_z is not None and
                  new_sess_z.session_id != sess_z.session_id,
                  f"old={sess_z.session_id} new={getattr(new_sess_z, 'session_id', None)}")
            check("l'ancienne session zombie est fermee", not sess_z.is_alive())
            check("le nouveau client Z2 recoit hello-ack", bool(z2.wait_for("hello-ack", 1, 3.0)))

        # --- 8bis. Exception de traitement d'une reponse -> session conservee ---
        print("\n[8bis] Erreur de traitement d'une reponse ne ferme pas la session")
        err_cli = FakeClient(port, "device-ERR", "ErrModel")
        extra_clients.append(err_cli)
        err_cli.start()
        err_ok = wait_until(
            lambda: server.manager.get_by_client("device-ERR") is not None, 4.0)
        sess_err = server.manager.get_by_client("device-ERR") if err_ok else None
        check("session ERR creee", sess_err is not None)
        if sess_err is not None:
            orig_display = server.display_client_response

            def _boom(session, header, payload):
                if header.get("action") == "boom-action":
                    raise UnicodeEncodeError("charmap", "x", 0, 1, "boom")
                return orig_display(session, header, payload)

            server.display_client_response = _boom
            try:
                err_cli.send_frame("boom-action", "declenche erreur")
                time.sleep(0.3)
                err_cli.send_frame("deviceinfo", "apres-erreur")
                got_after = wait_until(
                    lambda: any("apres-erreur" in h[2] for h in sess_err.history), 3.0)
                check("session toujours active apres exception de traitement",
                      sess_err.is_alive() and
                      server.manager.get_by_client("device-ERR") is sess_err)
                check("reponse suivante traitee dans la meme session", got_after,
                      f"history={list(sess_err.history)[-3:]}")
            finally:
                server.display_client_response = orig_display

        # --- 8ter. Commande en attente -> livree a la reconnexion ---
        print("\n[8ter] Commande mise en attente et livree apres reconnexion")
        q1 = FakeClient(port, "device-Q", "QModel")
        extra_clients.append(q1)
        q1.start()
        q_ok = wait_until(
            lambda: server.manager.get_by_client("device-Q") is not None, 4.0)
        sess_q = server.manager.get_by_client("device-Q") if q_ok else None
        check("session Q creee", sess_q is not None)
        if sess_q is not None:
            server.set_active_session(sess_q.session_id)
            q1.close()
            wait_until(lambda: server.get_active_session() is None and
                       server.manager.get_by_client("device-Q") is None, 4.0)
            ok_q, res_q = server.control_send(None, "getLocation")
            check("commande mise en attente quand le client actif est hors ligne",
                  ok_q and isinstance(res_q, str), f"res={res_q!r}")
            q2 = FakeClient(port, "device-Q", "QModel")
            extra_clients.append(q2)
            q2.start()
            reconnected = wait_until(
                lambda: (server.manager.get_by_client("device-Q") is not None and
                         server.manager.get_by_client("device-Q") is not sess_q), 4.0)
            new_sess_q = server.manager.get_by_client("device-Q")
            check("client Q reconnecte avec une nouvelle session", reconnected)
            cmds = q2.wait_for("cmd", 1, 3.0) if reconnected else []
            check("commande en attente livree apres reconnexion",
                  any("getLocation" in c for c in cmds), f"cmds={cmds}")
            delivered = wait_until(
                lambda: new_sess_q is not None and len(new_sess_q.history) > 0, 3.0)
            check("reponse a la commande en attente enregistree",
                  delivered and any("reply-from-device-Q" in h[2]
                                    for h in new_sess_q.history),
                  f"history={list(new_sess_q.history) if new_sess_q else None}")
            check("terminal actif restaure sur la reconnexion Q",
                  server.get_active_session() is new_sess_q)

        # --- 8quater. File de commandes persistee sur disque ---
        print("\n[8quater] Persistance de la file de commandes en attente")
        persist_file = os.path.join(tempfile.gettempdir(),
                                    f"ebola_pending_test_{os.getpid()}.json")
        try:
            os.remove(persist_file)
        except OSError:
            pass
        persist_port = free_port()
        srv_p = ms.MultiClientServer(host="127.0.0.1", port=persist_port,
                                     pending_file=persist_file)
        srv_p2 = None
        p_cli = None
        try:
            check("queue en attente acceptee", srv_p.queue_pending_command("device-P", "getIP"))
            check("fichier de file cree", os.path.isfile(persist_file))
            srv_p2 = ms.MultiClientServer(host="127.0.0.1", port=persist_port,
                                          pending_file=persist_file)
            check("commande rechargee apres redemarrage serveur",
                  srv_p2.pending_command_count() == 1,
                  f"count={srv_p2.pending_command_count()}")
            srv_p2.start()
            p_cli = FakeClient(persist_port, "device-P", "PModel")
            p_cli.start()
            cmds_p = p_cli.wait_for("cmd", 1, 4.0)
            check("commande persistee livree apres hello-ack",
                  any("getIP" in c for c in cmds_p), f"cmds={cmds_p}")
            check("file vide apres livraison", srv_p2.pending_command_count() == 0)
        finally:
            if p_cli is not None:
                p_cli.close()
            if srv_p2 is not None:
                try:
                    srv_p2.stop()
                except Exception:
                    pass
            try:
                os.remove(persist_file)
            except OSError:
                pass

        # --- 8quinquies. EBOLARAT_REQUIRE_TOKEN refuse le demarrage sans token ---
        print("\n[8quinquies] EBOLARAT_REQUIRE_TOKEN=1 sans token")
        old_require = ms.REQUIRE_TOKEN
        ms.REQUIRE_TOKEN = True
        srv_req = None
        try:
            srv_req = ms.MultiClientServer(host="127.0.0.1", port=free_port(), auth_token=None)
            raised = False
            try:
                srv_req.start()
            except RuntimeError:
                raised = True
            check("demarrage refuse sans token quand REQUIRE_TOKEN=1", raised)
        finally:
            ms.REQUIRE_TOKEN = old_require
            if srv_req is not None and srv_req.sock is not None:
                try:
                    srv_req.stop()
                except Exception:
                    pass

        # --- 9. Arret / redemarrage serveur : reconnexion auto des clients ---
        print("\n[9] Arret puis redemarrage du serveur")
        for cl in (a, b, c, b2) + tuple(extra_clients):
            if cl is not None:
                try:
                    cl.close()
                except Exception:
                    pass
        a = b = c = b2 = None
        extra_clients = []
        server.stop()
        time.sleep(0.3)

        for idx in (1, 2, 3):
            rc = ReconnectingFakeClient(port, f"auto-{idx}", f"AutoModel{idx}")
            auto_clients.append(rc)
            rc.start()
        time.sleep(0.6)  # les clients tentent de se connecter serveur eteint

        server2 = ms.MultiClientServer(host="127.0.0.1", port=port, auth_token=None)
        server2.start()
        back = wait_until(
            lambda: server2.manager.count() == 3 and all(
                server2.manager.get_by_client(f"auto-{i}") is not None for i in (1, 2, 3)),
            8.0)
        check("les 3 clients reviennent apres redemarrage serveur", back,
              f"count={server2.manager.count()}")
        check("les 3 clients ont recu hello-ack apres reconnexion",
              all(bool(rc.wait_for("hello-ack", 1, 2.0)) for rc in auto_clients))
        check("chaque client a bien tente puis reussi une reconnexion",
              all(rc.connections >= 1 for rc in auto_clients),
              f"connections={[rc.connections for rc in auto_clients]}")

        s_auto2 = server2.manager.get_by_client("auto-2")
        if s_auto2 is not None:
            server2.set_active_session(s_auto2.session_id)
            server2.send_to_active("deviceInfo")
            got = auto_clients[1].wait_for("cmd", 1, 3.0)
            check("commande routee vers auto-2 apres reconnexion",
                  len(got) >= 1 and got[-1].strip() == "deviceInfo", f"got={got}")
            wait_until(lambda: len(s_auto2.history) > 0, 3.0)
            check("reponse de auto-2 enregistree dans sa session",
                  any("reply-from-auto-2" in h[2] for h in s_auto2.history),
                  f"history={list(s_auto2.history)}")

    finally:
        for client in (a, b, c, b2, *extra_clients, *auto_clients):
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
        if server2 is not None:
            try:
                server2.stop()
            except Exception:
                pass
        server.stop()

    passed = sum(1 for _, ok in RESULTS if ok)
    total = len(RESULTS)
    print(f"\n=== RESULTAT : {passed}/{total} tests passes ===")
    if passed != total:
        print("Echecs :", [n for n, ok in RESULTS if not ok])
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
