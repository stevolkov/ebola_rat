#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
Superviseur du bot Telegram pour la console web autonome (ebolarat_web.py).

Lance `ebolarat_bot.py` en sous-processus avec les variables de controle
distant (EBOLARAT_CONTROL_URL / EBOLARAT_CONTROL_TOKEN) pour que le bot
pilote le serveur de commandes heberge par la console, sans demarrer ni
serveur ni console web de son cote. Le bot peut ainsi etre demarre, arrete
ou redemarre depuis l'interface web independamment du serveur de commandes.
"""

import os
import re
import subprocess
import sys
import threading
import time

MAX_BOT_LOG_CHARS = 24000
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def parse_env_file(path):
    """Lit un fichier .env simple (KEY=VALUE) et retourne un dict."""
    values = {}
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return values
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


class BotSupervisor:
    """Cycle de vie du sous-processus ebolarat_bot.py (mode controle distant)."""

    def __init__(self, project_root, control_url, control_token,
                 python_exe=None, max_log_chars=MAX_BOT_LOG_CHARS):
        self.project_root = os.path.abspath(project_root)
        self.control_url = str(control_url or "").rstrip("/")
        self.control_token = control_token or ""
        self.python_exe = python_exe or sys.executable
        self.max_log_chars = int(max_log_chars)
        self._lock = threading.RLock()
        self._job = None
        self._last_start_error = ""

    # --- environnement du processus enfant ----------------------------------
    def build_child_env(self):
        """Environnement du bot : os.environ + .env (relu a chaque demarrage)."""
        env = os.environ.copy()
        env.update(parse_env_file(os.path.join(self.project_root, ".env")))
        env["EBOLARAT_CONTROL_URL"] = self.control_url
        env["EBOLARAT_CONTROL_TOKEN"] = self.control_token
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        return env

    # --- etat ---------------------------------------------------------------
    def state(self):
        with self._lock:
            job = self._job
            if job is None:
                return {
                    "running": False,
                    "status": "stopped",
                    "pid": None,
                    "started_at": None,
                    "finished_at": None,
                    "exit_code": None,
                    "error": self._last_start_error,
                    "log": "",
                }
            proc = job.get("proc")
            alive = proc is not None and proc.poll() is None
            status = job["status"]
            if status == "running" and not alive:
                # Le thread lecteur va basculer le statut ; on reflete deja
                # l'etat reel du processus pour l'interface.
                status = "stopping" if job.get("stop_requested") else "error"
            return {
                "running": bool(alive),
                "status": status,
                "pid": job.get("pid"),
                "started_at": job.get("started_at"),
                "finished_at": job.get("finished_at"),
                "exit_code": job.get("exit_code"),
                "error": job.get("error") or "",
                "log": job.get("log") or "",
            }

    @property
    def running(self):
        with self._lock:
            job = self._job
            proc = job.get("proc") if job else None
            return bool(proc is not None and proc.poll() is None)

    # --- journal ------------------------------------------------------------
    def _append_log(self, job, line):
        with self._lock:
            log = job.get("log", "") + line + "\n"
            if len(log) > self.max_log_chars:
                log = log[-self.max_log_chars:]
            job["log"] = log

    def _read_loop(self, job):
        proc = job["proc"]
        try:
            for raw_line in proc.stdout:
                line = _ANSI_RE.sub("", raw_line).replace("\r", "").rstrip("\n")
                if line:
                    self._append_log(job, line)
        except Exception as exc:
            self._append_log(job, f"Lecture du journal du bot interrompue : {exc}")
        try:
            exit_code = proc.wait()
        except Exception:
            exit_code = None
        with self._lock:
            job["exit_code"] = exit_code
            job["finished_at"] = time.time()
            if job.get("stop_requested"):
                job["status"] = "stopped"
                job["error"] = ""
            else:
                job["status"] = "error" if exit_code not in (0, None) else "stopped"
                job["error"] = (
                    f"Le bot Telegram s'est arrêté (code {exit_code}). Consultez le journal."
                    if exit_code not in (0, None)
                    else "Le bot Telegram s'est arrêté.")

    # --- cycle de vie -------------------------------------------------------
    def start(self):
        env = self.build_child_env()
        token = (env.get("TELEGRAM_BOT_TOKEN") or "").strip()
        admins = (env.get("TELEGRAM_ADMIN_IDS") or "").strip()
        if not token:
            message = ("TELEGRAM_BOT_TOKEN manquant : renseignez-le dans .env "
                       "avant de démarrer le bot Telegram.")
            with self._lock:
                self._last_start_error = message
            return False, message
        if not admins:
            message = ("TELEGRAM_ADMIN_IDS manquant : renseignez au moins un ID "
                       "admin Telegram dans .env avant de démarrer le bot.")
            with self._lock:
                self._last_start_error = message
            return False, message
        script = os.path.join(self.project_root, "ebolarat_bot.py")
        if not os.path.isfile(script):
            message = "ebolarat_bot.py introuvable dans le dossier du projet."
            with self._lock:
                self._last_start_error = message
            return False, message

        with self._lock:
            if self._job is not None:
                proc = self._job.get("proc")
                if proc is not None and proc.poll() is None:
                    return False, "Le bot Telegram est déjà en marche."
            kwargs = {}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                proc = subprocess.Popen(
                    [self.python_exe, "-u", script],
                    cwd=self.project_root, env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                    **kwargs)
            except Exception as exc:
                message = f"Lancement du bot Telegram impossible : {exc}"
                self._last_start_error = message
                return False, message
            job = {
                "id": f"bot-{int(time.time() * 1000)}",
                "proc": proc,
                "pid": proc.pid,
                "status": "running",
                "started_at": time.time(),
                "finished_at": None,
                "exit_code": None,
                "error": "",
                "log": "",
                "stop_requested": False,
            }
            self._job = job
            self._last_start_error = ""
            thread = threading.Thread(target=self._read_loop, args=(job,),
                                      name="bot-supervisor-log", daemon=True)
        thread.start()
        return True, f"Bot Telegram démarré (PID {proc.pid})."

    def stop(self):
        with self._lock:
            job = self._job
            proc = job.get("proc") if job else None
            if proc is None or proc.poll() is not None:
                return False, "Le bot Telegram est déjà arrêté."
            job["stop_requested"] = True
            job["status"] = "stopping"
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass
        with self._lock:
            if job["status"] == "stopping":
                job["status"] = "stopped"
                job["finished_at"] = time.time()
                job["exit_code"] = proc.poll()
        return True, "Bot Telegram arrêté."

    def restart(self):
        with self._lock:
            proc = self._job.get("proc") if self._job else None
            was_running = bool(proc is not None and proc.poll() is None)
        if was_running:
            self.stop()
        ok, message = self.start()
        if ok and was_running:
            return True, "Bot Telegram redémarré."
        return ok, message
