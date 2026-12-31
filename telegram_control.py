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
import threading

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
