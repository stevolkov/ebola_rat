#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
[FIX] Couche de pilotage du serveur multiclient pour la telecommande Telegram.

Enveloppe MultiClientServer dans le meme processus :
  - demarrage / arret / redemarrage du serveur TCP sans tuer le bot ;
  - acces structure aux sessions, au terminal actif, aux labels et logs ;
  - envoi de commandes (client actif, client cible, broadcast) ;
  - relais des evenements serveur (reponses clients, fichiers sauvegardes,
    sessions) via add_listener(), sans modifier le CLI ni le protocole.

Thread-safe : les methodes publiques peuvent etre appelees depuis les handlers
asyncio du bot ; les listeners sont appeles depuis les threads du serveur et
doivent etre non bloquants (le bot les pousse dans une asyncio.Queue).
"""

import errno
import json
import threading
import urllib.error
import urllib.request

from multiclient_server import MultiClientServer, DEFAULT_HOST, DEFAULT_PORT


def bind_error_message(host, port, exc):
    """Message lisible pour un echec de bind (repris de ebolarat.py)."""
    code = getattr(exc, "errno", None)
    msg = f"Impossible d'ecouter sur {host}:{port}: {exc}"
    if code in (errno.EADDRNOTAVAIL, 10049):
        msg += ("\nCette IP n'appartient pas a une interface locale "
                "(VPS derriere NAT ?) : utilise 0.0.0.0.")
    elif code in (errno.EADDRINUSE, 10048):
        msg += ("\nPort deja utilise : un autre serveur (ebolarat.py --shell) "
                "tourne peut-etre encore sur ce port.")
    elif code in (errno.EACCES, 10013):
        msg += "\nAcces refuse : port reserve (<1024) ou bloque par une politique locale."
    return msg


class ServerControl:
    """Controleur synchrone du serveur multiclient (utilise par le bot)."""

    def __init__(self, host=DEFAULT_HOST, port=DEFAULT_PORT, auth_token=None,
                 pending_file=None):
        self.host = host
        self.port = int(port)
        self.auth_token = auth_token
        self.pending_file = pending_file
        self.server = MultiClientServer(host=host, port=self.port, auth_token=auth_token,
                                        pending_file=pending_file)
        self._lock = threading.RLock()
        self._running = False
        self._last_error = ""
        self._listeners = []
        self._listeners_lock = threading.Lock()
        self.server.add_event_listener(self._on_server_event)

    # --- listeners ----------------------------------------------------------
    def add_listener(self, callback):
        if callback is None:
            return
        with self._listeners_lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback):
        with self._listeners_lock:
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass

    def _on_server_event(self, event):
        with self._listeners_lock:
            listeners = list(self._listeners)
        for callback in listeners:
            try:
                callback(event)
            except Exception:
                pass

    # --- cycle de vie serveur ----------------------------------------------
    @property
    def running(self):
        with self._lock:
            return self._running

    @property
    def last_error(self):
        with self._lock:
            return self._last_error

    def set_auth_token(self, token):
        """Change le token d'authentification du serveur en cours d'execution.

        Les sessions deja authentifiees restent connectees ; le nouveau token
        s'applique aux prochains handshakes (reconnexions et nouveaux clients).
        """
        value = (str(token).strip() if token else "") or None
        with self._lock:
            self.auth_token = value
            try:
                self.server.auth_token = value
            except Exception:
                pass
        return value

    def start(self):
        """Demarre le serveur TCP. Retourne (ok, message)."""
        with self._lock:
            if self._running:
                return False, "Le serveur est deja demarre."
            try:
                self.server.start()
            except OSError as e:
                self._last_error = bind_error_message(self.host, self.port, e)
                return False, self._last_error
            except Exception as e:
                self._last_error = f"Erreur demarrage serveur: {e}"
                return False, self._last_error
            self._running = True
            self._last_error = ""
            return True, f"Serveur demarre sur {self.host}:{self.port}"

    def stop(self):
        """Arrete le serveur TCP et deconnecte les clients. Retourne (ok, msg)."""
        with self._lock:
            if not self._running:
                return False, "Le serveur est deja arrete."
            try:
                self.server.stop()
            except Exception as e:
                return False, f"Erreur arret serveur: {e}"
            self._running = False
            return True, "Serveur arrete (les clients se reconnecteront au redemarrage)."

    def restart(self):
        with self._lock:
            if self._running:
                try:
                    self.server.stop()
                except Exception as e:
                    return False, f"Erreur arret serveur: {e}"
                self._running = False
            return self.start()

    def status(self):
        """Resume structure de l'etat serveur."""
        with self._lock:
            running = self._running
            last_error = self._last_error
        sessions = self.sessions() if running else []
        active = self.active_session() if running else None
        try:
            pending = self.server.pending_command_count()
        except Exception:
            pending = 0
        try:
            storage = self.server.storage_status()
        except Exception:
            storage = {}
        result = {
            "running": running,
            "host": self.host,
            "port": self.port,
            "last_error": last_error,
            "session_count": len(sessions),
            "pending_commands": pending,
            "active": self._session_info(active, sessions) if active else None,
        }
        result.update(storage)
        return result

    # --- sessions -----------------------------------------------------------
    @staticmethod
    def _session_info(session, sessions=None):
        if session is None:
            return None
        if sessions:
            for s in sessions:
                if s["session_id"] == session.session_id:
                    return {
                        "index": s["index"],
                        "session_id": s["session_id"],
                        "client_id": s["client_id"],
                        "label": s["label"],
                        "model": s["model"],
                        "state": s["state"],
                        "addr": s["addr"],
                        "is_active": s["is_active"],
                    }
        return {
            "index": 0,
            "session_id": session.session_id,
            "client_id": getattr(session, "client_id", None),
            "label": None,
            "model": "-",
            "state": getattr(session, "state", "?"),
            "addr": "-",
            "is_active": False,
        }

    def sessions(self):
        if not self.running:
            return []
        return self.server.snapshot_sessions()

    def active_session(self):
        if not self.running:
            return None
        return self.server.get_active_session()

    def resolve(self, ref):
        """Retourne (session, erreur) pour #index / label / prefixe."""
        if not self.running:
            return None, "Serveur arrete."
        return self.server.resolve_target_public(ref)

    def describe(self, session, sessions=None):
        """Courte etiquette lisible pour un client."""
        if session is None:
            return "aucun"
        label = self.server.session_label(session)
        cid = getattr(session, "client_id", None)
        sid = getattr(session, "session_id", "")[:8]
        if label:
            return f"{label} ({cid[:8] if cid else sid})"
        return (cid[:8] if cid else sid) or "?"

    def session_label(self, session):
        """Label utilisateur d'une session (ou None)."""
        try:
            return self.server.session_label(session)
        except Exception:
            return None

    def select(self, ref):
        """Selectionne le terminal actif. Retourne (ok, session|message)."""
        with self._lock:
            if not self._running:
                return False, "Serveur arrete."
            return self.server.control_select(ref)

    def disconnect(self, ref):
        with self._lock:
            if not self._running:
                return False, "Serveur arrete."
            return self.server.control_disconnect(ref)

    # --- commandes ----------------------------------------------------------
    def send(self, command, ref=None):
        """Envoie une commande au terminal actif (ref=None) ou cible.

        Retourne (ok, session|message d'erreur).
        """
        with self._lock:
            if not self._running:
                return False, "Serveur arrete."
            return self.server.control_send(ref, command)

    def broadcast(self, command):
        """Retourne (sent, total, message)."""
        with self._lock:
            if not self._running:
                return 0, 0, "Serveur arrete."
            command = "" if command is None else str(command).strip()
            if not command:
                return 0, 0, "Commande vide."
            sent, total = self.server.control_broadcast(command)
            return sent, total, f"Commande envoyee a {sent}/{total} client(s)."

    # --- labels / logs ------------------------------------------------------
    def label(self, ref, label):
        with self._lock:
            if not self._running:
                return False, "Serveur arrete."
            ok, res = self.server.control_label(ref, label)
            if not ok:
                return False, res
            return True, f"Label '{label.strip()}' associe a {self.describe(res)}."

    def unlabel(self, label):
        with self._lock:
            if not self._running:
                return False, "Serveur arrete."
            return self.server.control_unlabel(label)

    def logs(self, ref=None):
        with self._lock:
            if not self._running:
                return False, "Serveur arrete."
            return self.server.control_logs(ref)


# ===========================================================================
# Controle distant (bot Telegram separe de la console web autonome)
# ===========================================================================
class RemoteSession:
    """Vue locale d'une session renvoyee par l'API de controle de la console."""

    def __init__(self, data):
        data = data or {}
        self.index = data.get("index", 0)
        self.session_id = data.get("session_id") or ""
        self.client_id = data.get("client_id")
        self.label = data.get("label")
        self.model = data.get("model") or "-"
        self.device_info = {"model": self.model}
        self.state = data.get("state") or "?"
        self.addr = data.get("addr") or "-"
        self.alive = bool(data.get("alive", True))
        self.is_active = bool(data.get("is_active", False))
        self.connected_at = data.get("connected_at")
        self.last_activity = data.get("last_activity")

    def is_alive(self):
        return self.alive

    def __repr__(self):
        return f"RemoteSession({self.session_id[:8]}, client={self.client_id})"


def _remote_event(raw):
    event = dict(raw or {})
    session = event.get("session")
    if isinstance(session, dict):
        event["session"] = RemoteSession(session)
    return event


class RemoteServerControl:
    """Meme interface que ServerControl, via l'API locale de la console web.

    Le bot Telegram lance par le superviseur (`ebolarat_web.py`) n'embarque ni
    serveur TCP ni console web : il pilote ceux de la console via HTTP local
    (en-tete X-Control-Token) et recoit les evenements serveur par polling.
    """

    def __init__(self, base_url, token="", default_host=DEFAULT_HOST,
                 default_port=DEFAULT_PORT, timeout=10.0):
        self.base_url = str(base_url or "").rstrip("/")
        self.token = token or ""
        self.default_host = default_host
        self.default_port = int(default_port)
        self.timeout = float(timeout)
        self._listeners = []
        self._listeners_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._last_error = ""
        self._fatal_sent = False
        self._fatal_after = 12

    # --- listeners ----------------------------------------------------------
    def add_listener(self, callback):
        if callback is None:
            return
        with self._listeners_lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback):
        with self._listeners_lock:
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass

    def _dispatch(self, event):
        with self._listeners_lock:
            listeners = list(self._listeners)
        for callback in listeners:
            try:
                callback(event)
            except Exception:
                pass

    # --- transport ----------------------------------------------------------
    def _request(self, method, path, body=None, timeout=None):
        url = self.base_url + path
        data = None
        headers = {"X-Control-Token": self.token, "Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return {"ok": False, "error": "Reponse invalide de la console web."}
            if not isinstance(payload, dict):
                return {"ok": False, "error": "Reponse invalide de la console web."}
            return payload
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
                if isinstance(payload, dict):
                    payload.setdefault("ok", False)
                    return payload
            except Exception:
                pass
            self._last_error = f"Console web : erreur HTTP {exc.code}."
            return {"ok": False, "error": self._last_error}
        except Exception as exc:
            self._last_error = f"Console web injoignable : {exc}"
            return {"ok": False, "error": self._last_error}

    # --- serveur ------------------------------------------------------------
    @property
    def running(self):
        data = self._request("GET", "/api/control/status")
        if data.get("ok") and isinstance(data.get("status"), dict):
            return bool(data["status"].get("running"))
        return False

    @property
    def last_error(self):
        data = self._request("GET", "/api/control/status")
        if data.get("ok") and isinstance(data.get("status"), dict):
            return data["status"].get("last_error", "") or ""
        return self._last_error

    def status(self):
        data = self._request("GET", "/api/control/status")
        if data.get("ok") and isinstance(data.get("status"), dict):
            return data["status"]
        return {
            "running": False,
            "host": self.default_host,
            "port": self.default_port,
            "last_error": self._last_error or str(data.get("error") or ""),
            "session_count": 0,
            "pending_commands": 0,
            "active": None,
        }

    def _server_action(self, action):
        data = self._request("POST", f"/api/control/{action}", body={})
        message = data.get("message") or data.get("error") or ""
        return bool(data.get("ok")), str(message)

    def start(self):
        return self._server_action("start")

    def stop(self):
        return self._server_action("stop")

    def restart(self):
        return self._server_action("restart")

    # --- sessions -----------------------------------------------------------
    def sessions(self):
        data = self._request("GET", "/api/control/sessions")
        if not data.get("ok"):
            return []
        return [dict(s) for s in (data.get("sessions") or []) if isinstance(s, dict)]

    def active_session(self):
        data = self._request("GET", "/api/control/active")
        if not data.get("ok"):
            return None
        session = data.get("session")
        return RemoteSession(session) if isinstance(session, dict) else None

    def resolve(self, ref):
        data = self._request("POST", "/api/control/resolve", body={"ref": ref})
        if data.get("ok") and isinstance(data.get("session"), dict):
            return RemoteSession(data["session"]), None
        return None, str(data.get("error") or "Client introuvable")

    def describe(self, session, sessions=None):
        if session is None:
            return "aucun"
        if isinstance(session, dict):
            label = session.get("label")
            cid = session.get("client_id")
            sid = str(session.get("session_id") or "")
        else:
            label = getattr(session, "label", None)
            cid = getattr(session, "client_id", None)
            sid = str(getattr(session, "session_id", "") or "")
        short_sid = sid[:8]
        if label:
            return f"{label} ({cid[:8] if cid else short_sid})"
        return (cid[:8] if cid else short_sid) or "?"

    def select(self, ref):
        data = self._request("POST", "/api/control/select", body={"ref": ref})
        if data.get("ok") and isinstance(data.get("session"), dict):
            return True, RemoteSession(data["session"])
        return False, str(data.get("error") or data.get("message")
                          or "Selection impossible.")

    def disconnect(self, ref):
        data = self._request("POST", "/api/control/disconnect", body={"ref": ref})
        return bool(data.get("ok")), str(data.get("message") or data.get("error") or "")

    # --- commandes ----------------------------------------------------------
    def send(self, command, ref=None):
        data = self._request("POST", "/api/control/send",
                             body={"command": command, "ref": ref},
                             timeout=max(self.timeout, 45.0))
        if not data.get("ok"):
            return False, str(data.get("error") or "Echec d'envoi")
        if data.get("queued"):
            return True, str(data.get("message") or "Commande mise en attente.")
        session = data.get("session")
        if isinstance(session, dict):
            return True, RemoteSession(session)
        return True, str(data.get("message") or "Commande envoyee.")

    def broadcast(self, command):
        data = self._request("POST", "/api/control/broadcast",
                             body={"command": command},
                             timeout=max(self.timeout, 45.0))
        if not data.get("ok"):
            return 0, 0, str(data.get("error") or "Diffusion impossible.")
        return (int(data.get("sent", 0) or 0), int(data.get("total", 0) or 0),
                str(data.get("message") or ""))

    # --- labels / logs ------------------------------------------------------
    def label(self, ref, label):
        data = self._request("POST", "/api/control/label",
                             body={"ref": ref, "label": label})
        return bool(data.get("ok")), str(data.get("message") or data.get("error") or "")

    def unlabel(self, label):
        data = self._request("POST", "/api/control/unlabel", body={"label": label})
        return bool(data.get("ok")), str(data.get("message") or data.get("error") or "")

    def logs(self, ref=None):
        data = self._request("POST", "/api/control/logs", body={"ref": ref})
        if data.get("ok"):
            return True, str(data.get("text") or "")
        return False, str(data.get("error") or "Historique indisponible.")

    # --- evenements ---------------------------------------------------------
    def start_events(self, on_fatal=None):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._fatal_sent = False
        self._thread = threading.Thread(target=self._event_loop, args=(on_fatal,),
                                        name="remote-control-events", daemon=True)
        self._thread.start()

    def stop_events(self):
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        self._thread = None

    def _check_fatal(self, failures, on_fatal):
        if failures >= self._fatal_after and not self._fatal_sent:
            self._fatal_sent = True
            if callable(on_fatal):
                try:
                    on_fatal()
                except Exception:
                    pass

    def _event_loop(self, on_fatal=None):
        cursor = None
        failures = 0
        while not self._stop.is_set():
            if cursor is None:
                data = self._request("GET", "/api/control/events?after=-1", timeout=5.0)
                if data.get("ok"):
                    try:
                        cursor = int(data.get("last_id", 0) or 0)
                    except (TypeError, ValueError):
                        cursor = 0
                    failures = 0
                else:
                    failures += 1
                    self._check_fatal(failures, on_fatal)
                    self._stop.wait(0.25)
                    continue
            data = self._request("GET", f"/api/control/events?after={cursor}", timeout=5.0)
            if data.get("ok"):
                failures = 0
                try:
                    last_id = int(data.get("last_id", cursor) or 0)
                except (TypeError, ValueError):
                    last_id = cursor
                if last_id < cursor:
                    cursor = last_id
                for raw in data.get("events") or []:
                    if not isinstance(raw, dict):
                        continue
                    try:
                        event_id = int(raw.get("id", 0) or 0)
                    except (TypeError, ValueError):
                        event_id = 0
                    if event_id:
                        cursor = max(cursor, event_id)
                    self._dispatch(_remote_event(raw))
                cursor = max(cursor, last_id)
            else:
                failures += 1
                self._check_fatal(failures, on_fatal)
            self._stop.wait(0.25)
