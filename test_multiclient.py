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
import time
import socket
import struct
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
                if action == "cmd" and self.auto_reply:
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


def main():
    port = free_port()
    server = ms.MultiClientServer(host="127.0.0.1", port=port, auth_token=None)
    server.start()

    a = b = c = None
    b2 = None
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

    finally:
        for client in (a, b, c, b2):
            if client is not None:
                try:
                    client.close()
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
