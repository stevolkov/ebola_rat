#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
[FIX] Preparation des captures pour Telegram : decoupage des fichiers trop
volumineux pour la limite Bot API (~50 Mo par fichier).

Strategie :
  - fichier <= max_bytes : envoye tel quel (aucune copie) ;
  - video > max_bytes et ffmpeg/ffprobe disponibles : decoupage en segments
    MP4 lisibles (-c copy, sans reencodage), chacun <= max_bytes ;
  - sinon (pas de ffmpeg, format non video, ou segment trop gros) : decoupage
    binaire en parties .partNNN a rejoindre (script/commande fournie dans la
    legende Telegram).

Toutes les operations disque sont synchrones : le bot les appelle via
asyncio.to_thread() pour ne pas bloquer la boucle asyncio.
"""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

DEFAULT_MAX_UPLOAD_BYTES = 45 * 1024 * 1024   # marge de securite sous les 50 Mo Bot API
PHOTO_SAFE_BYTES = 9 * 1024 * 1024            # sendPhoto Bot API ~10 Mo
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".webm", ".3gp", ".m4v"}


def is_video_path(path):
    return Path(path).suffix.lower() in VIDEO_EXTENSIONS


def ffmpeg_available():
    """Vrai si ffmpeg ET ffprobe sont installes (segments video lisibles)."""
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def split_binary(path, max_bytes):
    """Decoupe un fichier en parties binaires <= max_bytes.

    Retourne (parts:list[Path], workdir:Path).
    """
    src_path = Path(path)
    max_bytes = int(max_bytes)
    if max_bytes <= 0:
        raise ValueError("max_bytes doit etre > 0")
    workdir = Path(tempfile.mkdtemp(prefix="tg_parts_", dir=str(src_path.parent)))
    parts = []
    idx = 1
    try:
        with open(src_path, "rb") as src:
            while True:
                remaining = max_bytes
                part_path = workdir / f"{src_path.stem}.part{idx:03d}{src_path.suffix}"
                wrote = 0
                with open(part_path, "wb") as dst:
                    while remaining > 0:
                        buf = src.read(min(1024 * 1024, remaining))
                        if not buf:
                            break
                        dst.write(buf)
                        wrote += len(buf)
                        remaining -= len(buf)
                if wrote == 0:
                    try:
                        part_path.unlink()
                    except OSError:
                        pass
                    break
                parts.append(part_path)
                idx += 1
                if wrote < max_bytes:
                    break
        if not parts:
            raise OSError("fichier vide")
        return parts, workdir
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise


def _probe_duration(ffprobe, path):
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace")
        if out.returncode != 0:
            return None
        value = (out.stdout or "").strip().splitlines()
        if not value:
            return None
        return float(value[0])
    except Exception:
        return None


def split_video_ffmpeg(path, max_bytes):
    """Tente un decoupage en segments MP4 lisibles via ffmpeg.

    Retourne (parts:list[Path], workdir:Path) ou None si indisponible/echec
    ou si un segment depasse encore max_bytes.
    """
    src_path = Path(path)
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        return None
    size = src_path.stat().st_size
    duration = _probe_duration(ffprobe, src_path)
    if not duration or duration <= 0:
        return None
    # marge 15% pour les keyframes / en-tetes de segment
    seg_time = max(1, int(duration * (max_bytes * 0.85) / max(1, size)))
    workdir = Path(tempfile.mkdtemp(prefix="tg_video_", dir=str(src_path.parent)))
    pattern = str(workdir / "part_%03d.mp4")
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src_path),
        "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy",
        "-f", "segment", "-segment_time", str(seg_time),
        "-reset_timestamps", "1", "-avoid_negative_ts", "make_zero",
        pattern,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800,
                              encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            shutil.rmtree(workdir, ignore_errors=True)
            return None
        parts = sorted(workdir.glob("part_*.mp4"))
        if not parts:
            shutil.rmtree(workdir, ignore_errors=True)
            return None
        for part in parts:
            if part.stat().st_size <= 0 or part.stat().st_size > max_bytes:
                shutil.rmtree(workdir, ignore_errors=True)
                return None
        return parts, workdir
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        return None


def prepare_for_telegram(path, max_bytes=DEFAULT_MAX_UPLOAD_BYTES, prefer_ffmpeg=True):
    """Prepare un fichier pour l'envoi Telegram.

    Retourne un dict :
      parts     : list[str] fichiers a envoyer (le premier peut etre l'original)
      workdir   : dossier temporaire a supprimer apres envoi (ou None)
      split     : True si le fichier a ete decoupe
      playable  : True si les parties sont des videos lisibles (send_video)
      total_parts, original_size, original
    """
    src_path = Path(path).resolve()
    size = src_path.stat().st_size
    max_bytes = int(max_bytes)
    if size <= max_bytes:
        return {
            "parts": [str(src_path)],
            "workdir": None,
            "split": False,
            "playable": is_video_path(src_path),
            "total_parts": 1,
            "original_size": size,
            "original": str(src_path),
        }
    plan = None
    if prefer_ffmpeg and is_video_path(src_path):
        plan = split_video_ffmpeg(src_path, max_bytes)
        if plan is not None:
            parts, workdir = plan
            return {
                "parts": [str(p) for p in parts],
                "workdir": str(workdir),
                "split": True,
                "playable": True,
                "total_parts": len(parts),
                "original_size": size,
                "original": str(src_path),
            }
    parts, workdir = split_binary(src_path, max_bytes)
    return {
        "parts": [str(p) for p in parts],
        "workdir": str(workdir),
        "split": True,
        "playable": False,
        "total_parts": len(parts),
        "original_size": size,
        "original": str(src_path),
    }


def cleanup_plan(plan):
    """Supprime le dossier temporaire d'un plan (jamais le fichier original)."""
    if not plan:
        return
    workdir = plan.get("workdir")
    if workdir:
        try:
            shutil.rmtree(workdir, ignore_errors=True)
        except Exception:
            pass


def reassembly_hint(parts, original_name):
    """Instructions courtes de reassemblage pour les parties binaires."""
    names = [Path(p).name for p in parts]
    if not names:
        return ""
    if len(names) > 6:
        return ("Fichier binaire decoupe : concatene les parties dans l'ordre "
                f"(part001..part{len(names):03d}) pour reconstituer {original_name}.")
    if os.name == "nt":
        return ("Windows : copy /b " + " + ".join(names)
                + f" \"{original_name}\"")
    return ("Linux : cat " + " ".join(f'"{n}"' for n in names)
            + f" > \"{original_name}\"")
