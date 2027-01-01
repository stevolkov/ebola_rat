#!/usr/bin/python
# -*- coding: utf-8 -*-
"""Stockage persistant des tokens partages generes/utilises par la console web.

Les tokens sont enregistres en clair dans `web_tokens.json` (fichier local non
versionne, protege par l'authentification de la console) afin de pouvoir les
retrouver plus tard et reconstruire un APK avec le meme token.
"""

import json
import os
import re
import secrets
import threading
import time

MAX_TOKENS = 100
TOKEN_PREFIX = "eb_"


def update_env_value(path, key, value):
    """Met a jour (ou ajoute) KEY=VALUE dans un fichier .env en conservant le reste.

    Ecriture atomique ; leve OSError en cas d'echec.
    """
    path = os.path.abspath(path)
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
            text = fh.read()
    except OSError:
        text = ""
    lines = text.splitlines()
    pattern = re.compile(r"^\s*" + re.escape(key) + r"\s*=")
    new_line = f"{key}={(value or '').strip()}"
    replaced = False
    out = []
    for line in lines:
        if pattern.match(line):
            if not replaced:
                out.append(new_line)
                replaced = True
            # les doublons actifs de la cle sont supprimes
        else:
            out.append(line)
    if not replaced:
        if out and out[-1].strip() != "":
            out.append("")
        out.append(new_line)
    content = "\n".join(out) + "\n"
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return True


class TokenStore:
    """Liste thread-safe de tokens avec persistance JSON atomique."""

    def __init__(self, path, max_entries=MAX_TOKENS):
        self.path = os.path.abspath(path)
        self.max_entries = int(max_entries)
        self._lock = threading.RLock()
        self._entries = []
        self._load()

    # --- persistance --------------------------------------------------------
    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            self._entries = []
            return
        raw = data.get("tokens") if isinstance(data, dict) else data
        entries = []
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                token = item.get("token")
                if not isinstance(token, str) or not token.strip():
                    continue
                try:
                    created = float(item.get("created_at") or time.time())
                except (TypeError, ValueError):
                    created = time.time()
                last_used = item.get("last_used_at")
                try:
                    last_used = float(last_used) if last_used else None
                except (TypeError, ValueError):
                    last_used = None
                try:
                    uses = int(item.get("uses") or 0)
                except (TypeError, ValueError):
                    uses = 0
                entries.append({
                    "id": str(item.get("id") or secrets.token_hex(6)),
                    "token": token.strip(),
                    "created_at": created,
                    "last_used_at": last_used,
                    "uses": uses,
                    "last_build": str(item.get("last_build") or ""),
                })
        entries.sort(key=self._sort_key, reverse=True)
        self._entries = entries[:self.max_entries]

    @staticmethod
    def _sort_key(entry):
        return (entry.get("last_used_at") or entry.get("created_at") or 0.0)

    def _save_locked(self):
        try:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "tokens": self._entries}, fh,
                          ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except OSError:
            pass

    def _trim_locked(self):
        if len(self._entries) > self.max_entries:
            self._entries.sort(key=self._sort_key, reverse=True)
            self._entries = self._entries[:self.max_entries]

    # --- API ----------------------------------------------------------------
    def list(self):
        with self._lock:
            return [dict(entry) for entry in self._entries]

    @property
    def count(self):
        with self._lock:
            return len(self._entries)

    def generate(self):
        with self._lock:
            token = TOKEN_PREFIX + secrets.token_urlsafe(24)
            entry = {
                "id": secrets.token_hex(6),
                "token": token,
                "created_at": time.time(),
                "last_used_at": None,
                "uses": 0,
                "last_build": "",
            }
            self._entries.insert(0, entry)
            self._trim_locked()
            self._save_locked()
            return dict(entry)

    def remember(self, token):
        """Ajoute un token a l'historique s'il n'y est pas deja (sans usage)."""
        if not isinstance(token, str):
            return None
        token = token.strip()
        if not token:
            return None
        with self._lock:
            for entry in self._entries:
                if entry["token"] == token:
                    return dict(entry)
            entry = {
                "id": secrets.token_hex(6),
                "token": token,
                "created_at": time.time(),
                "last_used_at": None,
                "uses": 0,
                "last_build": "",
            }
            self._entries.insert(0, entry)
            self._trim_locked()
            self._save_locked()
            return dict(entry)

    def record_use(self, token, apk_name=""):
        if not isinstance(token, str):
            return None
        token = token.strip()
        if not token:
            return None
        now = time.time()
        with self._lock:
            for entry in self._entries:
                if entry["token"] == token:
                    entry["uses"] = int(entry.get("uses") or 0) + 1
                    entry["last_used_at"] = now
                    if apk_name:
                        entry["last_build"] = str(apk_name)
                    self._entries.sort(key=self._sort_key, reverse=True)
                    self._save_locked()
                    return dict(entry)
            entry = {
                "id": secrets.token_hex(6),
                "token": token,
                "created_at": now,
                "last_used_at": now,
                "uses": 1,
                "last_build": str(apk_name or ""),
            }
            self._entries.insert(0, entry)
            self._trim_locked()
            self._save_locked()
            return dict(entry)

    def delete(self, entry_id):
        with self._lock:
            before = len(self._entries)
            self._entries = [entry for entry in self._entries
                             if entry.get("id") != entry_id]
            if len(self._entries) == before:
                return False
            self._save_locked()
            return True
