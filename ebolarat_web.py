#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
Console web autonome EbolaRAT — interface principale.

Un seul service a lancer (systemd, terminal...) :
  - console web (HTTP Basic Auth, build APK, fichiers, activite) ;
  - serveur de commandes TCP multiclient (clients Android) ;
  - superviseur du bot Telegram (processus separe, demarrable/arretable
    depuis l'interface web sans couper le serveur ni la console).

Le bot Telegram lance par ce superviseur parle a la console via une API locale
protegee par un jeton ephemere (EBOLARAT_CONTROL_TOKEN) : il pilote les memes
clients, sans embarquer ni serveur TCP ni console web.

Usage :
  python ebolarat_web.py            (console + serveur + bot si BOT_AUTOSTART=1)
  python ebolarat_web.py --check    (verifie la configuration sans demarrer)
"""

import logging
import os
import secrets
import signal
import sys
import threading
from pathlib import Path

from bot_supervisor import BotSupervisor, parse_env_file
from telegram_control import ServerControl
from web_console import WebConsole

BASE_DIR = Path(__file__).resolve().parent
LOG = logging.getLogger("ebolarat_web")


def _env_bool(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on", "oui")


def _load_env():
    """Charge BASE_DIR/.env dans os.environ sans ecraser l'existant."""
    values = parse_env_file(str(BASE_DIR / ".env"))
    for key, value in values.items():
        if key not in os.environ:
            os.environ[key] = value


def load_config():
    _load_env()
    password = os.environ.get("WEB_PASSWORD") or ""
    if not password:
        raise ValueError(
            "WEB_PASSWORD manquant : definissez un mot de passe pour la console "
            "web dans .env (avec WEB_USER, WEB_HOST, WEB_PORT).")
    user = (os.environ.get("WEB_USER") or "admin").strip() or "admin"
    host = (os.environ.get("WEB_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    try:
        port = int(os.environ.get("WEB_PORT", "8080"))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise ValueError("WEB_PORT invalide (1..65535)")
    srv_host = (os.environ.get("EBOLARAT_HOST") or "0.0.0.0").strip() or "0.0.0.0"
    try:
        srv_port = int(os.environ.get("EBOLARAT_PORT", "3389"))
        if not 1 <= srv_port <= 65535:
            raise ValueError
    except ValueError:
        raise ValueError("EBOLARAT_PORT invalide (1..65535)")
    state_path = Path(os.environ.get("TELEGRAM_STATE_FILE", str(BASE_DIR / "bot_state.json")))
    pending_path = Path(os.environ.get(
        "EBOLARAT_PENDING_CMD_FILE", str(state_path.with_name("pending_commands.json"))))
    return {
        "web_host": host,
        "web_port": port,
        "web_user": user,
        "web_password": password,
        "srv_host": srv_host,
        "srv_port": srv_port,
        "srv_token": (os.environ.get("EBOLARAT_TOKEN") or "").strip() or None,
        "srv_autostart": _env_bool("EBOLARAT_AUTOSTART", True),
        "bot_autostart": _env_bool("BOT_AUTOSTART", False),
        "pending_file": pending_path,
    }


def _bot_control_url(host, port):
    """URL locale utilisee par le bot enfant pour joindre la console."""
    value = (host or "").strip()
    if value in ("", "0.0.0.0", "::", "localhost"):
        value = "127.0.0.1"
    if ":" in value and not value.startswith("["):
        value = f"[{value}]"
    return f"http://{value}:{port}"


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        cfg = load_config()
    except ValueError as exc:
        print(f"[ERREUR] {exc}")
        return 1
    if "--check" in sys.argv:
        display_host = "127.0.0.1" if cfg["web_host"] in ("0.0.0.0", "::") else cfg["web_host"]
        print(f"[OK] console web http://{display_host}:{cfg['web_port']} "
              f"(utilisateur={cfg['web_user']})")
        print(f"[OK] serveur de commandes {cfg['srv_host']}:{cfg['srv_port']} "
              f"(autostart={cfg['srv_autostart']})")
        print(f"[OK] bot Telegram supervise : demarrage auto={cfg['bot_autostart']} "
              f"(bouton dans l'interface sinon)")
        env = parse_env_file(str(BASE_DIR / ".env"))
        token_ok = bool((os.environ.get("TELEGRAM_BOT_TOKEN") or env.get("TELEGRAM_BOT_TOKEN") or "").strip())
        admins_ok = bool((os.environ.get("TELEGRAM_ADMIN_IDS") or env.get("TELEGRAM_ADMIN_IDS") or "").strip())
        print(f"[OK] configuration bot : TELEGRAM_BOT_TOKEN={'oui' if token_ok else 'NON'}, "
              f"TELEGRAM_ADMIN_IDS={'oui' if admins_ok else 'NON'}")
        return 0

    # Chemins relatifs (Dumps/, web_builds/, .env, Android_Code) resolus
    # depuis la racine du depot, comme pour ebolarat_bot.py.
    try:
        os.chdir(str(BASE_DIR))
    except OSError:
        pass

    control_token = secrets.token_urlsafe(32)
    control = ServerControl(host=cfg["srv_host"], port=cfg["srv_port"],
                            auth_token=cfg["srv_token"],
                            pending_file=cfg["pending_file"])
    if cfg["srv_autostart"]:
        ok, msg = control.start()
        if ok:
            LOG.info("Serveur de commandes: %s", msg)
        else:
            LOG.error("Serveur de commandes non demarre: %s", msg)
    else:
        LOG.info("Serveur de commandes arrete (EBOLARAT_AUTOSTART=0) : "
                 "utilisez le bouton Demarrer dans la console.")

    control_url = _bot_control_url(cfg["web_host"], cfg["web_port"])
    supervisor = BotSupervisor(BASE_DIR, control_url=control_url,
                               control_token=control_token)
    console = WebConsole(
        control, host=cfg["web_host"], port=cfg["web_port"],
        user=cfg["web_user"], password=cfg["web_password"],
        project_root=str(BASE_DIR), control_token=control_token,
        bot_supervisor=supervisor)
    try:
        console.start()
    except Exception as exc:
        LOG.error("Console web non demarree sur %s:%s : %s",
                  cfg["web_host"], cfg["web_port"], exc)
        try:
            if control.running:
                control.stop()
        except Exception:
            pass
        return 1
    LOG.info("Console web active sur http://%s:%s (utilisateur=%s)",
             cfg["web_host"], console.port, cfg["web_user"])
    LOG.info("Serveur de commandes %s sur %s:%s",
             "en ecoute" if control.running else "arrete",
             cfg["srv_host"], cfg["srv_port"])
    if cfg["bot_autostart"]:
        ok, msg = supervisor.start()
        if ok:
            LOG.info("%s", msg)
        else:
            LOG.error("Bot Telegram non demarre: %s", msg)
    else:
        LOG.info("Bot Telegram arrete : demarrez-le depuis l'interface web "
                 "(ou BOT_AUTOSTART=1 dans .env).")

    stop_event = threading.Event()

    def _on_signal(signum, frame):
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass
    try:
        while not stop_event.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        LOG.info("Arret de la console web...")
        try:
            console.stop()  # arrete aussi le bot Telegram supervise
        except Exception:
            pass
        try:
            if control.running:
                control.stop()
        except Exception:
            pass
        LOG.info("Console web arretee.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
