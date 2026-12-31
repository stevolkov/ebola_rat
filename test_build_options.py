#!/usr/bin/python
# -*- coding: utf-8 -*-
"""
Tests des options de build (sans lancer Gradle) :
  - echappement des noms d'application Android ;
  - patch strings.xml (app_name + textes d'aide) ;
  - patch config.java (IP, port, icone, token, mode messenger) ;
  - generation des icones (mipmaps + icone adaptative) via IconGenerator.java ;
  - sauvegarde/restauration de config.java et res/ apres build (succes ou echec).

Usage : python test_build_options.py
"""

import importlib.util
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib

import utils


RESULTS = []
TEMP_DIRS = []


def check(name, cond, detail=""):
    ok = bool(cond)
    RESULTS.append((name, ok))
    print(("  [PASS] " if ok else "  [FAIL] ") + name
          + ((" -> " + str(detail)) if (detail and not ok) else ""))
    return ok


def make_temp_dir(prefix):
    path = tempfile.mkdtemp(prefix=prefix)
    TEMP_DIRS.append(path)
    return path


def write_png(path, width, height, pixel):
    """Ecrit un PNG RGBA 8 bits sans dependance externe (pixel(x, y) -> (r,g,b,a))."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            raw.extend(pixel(x, y))

    def chunk(tag, data):
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(bytes(raw)))
           + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(png)


def png_size(path):
    with open(path, "rb") as f:
        sig = f.read(8)
        if sig != b"\x89PNG\r\n\x1a\n":
            raise ValueError("signature PNG invalide")
        length, tag = struct.unpack(">I4s", f.read(8))
        if tag != b"IHDR":
            raise ValueError("chunk IHDR attendu")
        data = f.read(length)
        return struct.unpack(">II", data[:8])


def snapshot_tree(root):
    snap = {}
    for base, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files):
            full = os.path.join(base, name)
            rel = os.path.relpath(full, root).replace("\\", "/")
            with open(full, "rb") as f:
                snap[rel] = f.read()
    return snap


def make_stub_project():
    """Cree un faux depot avec utils.py + Android_Code minimal."""
    root = make_temp_dir("ebola_buildopts_")
    shutil.copyfile(os.path.join(os.path.dirname(os.path.abspath(utils.__file__)), "utils.py"),
                    os.path.join(root, "utils.py"))
    config_path = os.path.join(root, "Android_Code", "app", "src", "main", "java",
                               "com", "example", "reverseshell2", "config.java")
    res_dir = os.path.join(root, "Android_Code", "app", "src", "main", "res")
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    os.makedirs(os.path.join(res_dir, "values"), exist_ok=True)
    os.makedirs(os.path.join(res_dir, "mipmap-mdpi"), exist_ok=True)
    config_src = (
        "package com.example.reverseshell2;\n"
        "public class config {\n"
        "    public static String IP = \"1.1.1.1\";\n"
        "    public static String port = \"1234\";\n"
        "    public static boolean icon = true;\n"
        "    public static boolean MESSENGER = false;\n"
        "    public static String TOKEN = \"\";\n"
        "}\n"
    )
    with open(config_path, "w", encoding="utf-8", newline="") as f:
        f.write(config_src)
    with open(os.path.join(res_dir, "values", "strings.xml"), "w",
              encoding="utf-8", newline="") as f:
        f.write('<resources>\n'
                '    <string name="app_name">Google Service Framework</string>\n'
                '    <string name="hint">Google Service Framework</string>\n'
                '</resources>\n')
    with open(os.path.join(res_dir, "marker.txt"), "wb") as f:
        f.write(b"marker-original")
    android_dir = os.path.join(root, "Android_Code")
    for name in ("gradlew", "gradlew.bat"):
        with open(os.path.join(android_dir, name), "w", encoding="utf-8") as f:
            f.write("@echo off\n")
    spec = importlib.util.spec_from_file_location(
        "utils_stub_" + str(abs(hash(root))), os.path.join(root, "utils.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return root, mod, config_path, res_dir


def test_escape_android_string():
    print("\n== Echappement des noms Android ==")
    check("nom simple inchange", utils._escape_android_string("Messages") == "Messages")
    check("espaces normalises",
          utils._escape_android_string("  Mon   App\nTest\t ") == "Mon App Test")
    check("apostrophe et guillemets",
          utils._escape_android_string("L'appli & <Test> \"X\"")
          == r"L\'appli &amp; &lt;Test&gt; \"X\"")
    check("antislash double",
          utils._escape_android_string(r"A\B") == r"A\\B")
    check("arobase en tete echappe",
          utils._escape_android_string("@app") == r"\@app")
    check("point interrogation en tete echappe",
          utils._escape_android_string("?app") == r"\?app")
    try:
        utils._escape_android_string("   ")
        check("nom vide refuse", False, "aucune ValueError")
    except ValueError:
        check("nom vide refuse", True)


def test_patch_strings_xml():
    print("\n== Patch strings.xml ==")
    tmp = make_temp_dir("ebola_strings_")
    path = os.path.join(tmp, "strings.xml")
    fixture = ('<?xml version="1.0" encoding="utf-8"?>\n'
               '<resources>\n'
               '    <string name="app_name">Google Service Framework</string>\n'
               '    <string name="hint">Activez « Google Service Framework » ici.</string>\n'
               '</resources>\n')
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(fixture)
    name = "L'appli & <Test>"
    utils._patch_strings_xml(path, name)
    with open(path, "r", encoding="utf-8") as f:
        patched = f.read()
    escaped = utils._escape_android_string(name)
    check("app_name remplace",
          f'<string name="app_name">{escaped}</string>' in patched)
    check("texte d'aide mis a jour",
          ("Activez « " + escaped + " » ici.") in patched)
    check("ancien nom absent", "Google Service Framework" not in patched)
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(patched)
        check("XML reste valide", root.tag == "resources")
    except Exception as e:
        check("XML reste valide", False, e)

    # Nom contenant la mention par defaut : pas de duplication.
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(fixture)
    utils._patch_strings_xml(path, "Google Service Framework Pro")
    with open(path, "r", encoding="utf-8") as f:
        patched2 = f.read()
    check("nom contenant l'ancien libelle non duplique",
          '<string name="app_name">Google Service Framework Pro</string>' in patched2
          and "Google Service Framework Pro Pro" not in patched2
          and "Activez « Google Service Framework Pro » ici." in patched2)

    missing = os.path.join(tmp, "missing.xml")
    origin = '<resources><string name="other">X</string></resources>'
    with open(missing, "w", encoding="utf-8", newline="") as f:
        f.write(origin)
    try:
        utils._patch_strings_xml(missing, "Test")
        check("app_name absent refuse", False, "aucune RuntimeError")
    except RuntimeError:
        with open(missing, "r", encoding="utf-8") as f:
            check("app_name absent refuse", f.read() == origin)


def test_patch_config_java():
    print("\n== Patch config.java ==")
    tmp = make_temp_dir("ebola_config_")
    path = os.path.join(tmp, "config.java")
    base = (
        "package com.example.reverseshell2;\n"
        "public class config {\n"
        "    public static String IP = \"1.1.1.1\";\n"
        "    public static String port = \"1234\";\n"
        "    public static boolean icon = true;\n"
        "    public static boolean MESSENGER = false;\n"
        "    public static String TOKEN = \"orig\";\n"
        "}\n"
    )

    def write(src):
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(src)

    def read():
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    write(base)
    utils._patch_config_java(path, "10.0.0.2", "4444", True, ui="messenger")
    src = read()
    check("IP mise a jour", 'String IP = "10.0.0.2"' in src)
    check("port mis a jour", 'String port = "4444"' in src)
    check("--icon visible -> icon=false", "boolean icon = false" in src)
    check("mode messenger active", "boolean MESSENGER = true" in src)
    check("token laisse intact sans option", 'String TOKEN = "orig"' in src)

    write(base)
    utils._patch_config_java(path, "10.0.0.3", "5555", False, token='a"b\\c', ui="classic")
    src = read()
    check("icone masquee par defaut -> icon=true", "boolean icon = true" in src)
    check("mode classic -> MESSENGER=false", "boolean MESSENGER = false" in src)
    check("token echappe", 'String TOKEN = "a\\"b\\\\c"' in src)

    write(base)
    utils._patch_config_java(path, "10.0.0.4", "6666", True)
    check("ui None -> MESSENGER=false", "boolean MESSENGER = false" in read())

    write(base)
    try:
        utils._patch_config_java(path, "10.0.0.5", "7777", True, ui="inconnu")
        check("UI inconnue refusee", False, "aucune ValueError")
    except ValueError:
        check("UI inconnue refusee", read() == base)

    broken = base.replace("public static boolean MESSENGER = false;\n", "")
    write(broken)
    try:
        utils._patch_config_java(path, "10.0.0.5", "7777", True, ui="messenger")
        check("champ MESSENGER manquant refuse", False, "aucune RuntimeError")
    except RuntimeError:
        check("champ MESSENGER manquant refuse", read() == broken)


def test_icon_generator():
    print("\n== Generateur d'icones ==")
    if not shutil.which("java"):
        print("  [SKIP] Java introuvable (test du generateur ignore)")
        return
    tmp = make_temp_dir("ebola_icons_")

    # 1) Image plein cadre : fond = couleur moyenne de la bordure (#336699).
    full_png = os.path.join(tmp, "full.png")
    write_png(full_png, 128, 128, lambda x, y: (51, 102, 153, 255))
    res_full = os.path.join(tmp, "res_full")
    os.makedirs(res_full)
    check("generation plein-cadre OK", utils._run_icon_generator(full_png, res_full))
    dens = [("mdpi", 48, 108), ("hdpi", 72, 162), ("xhdpi", 96, 216),
            ("xxhdpi", 144, 324), ("xxxhdpi", 192, 432)]
    sizes_ok = True
    files_ok = True
    for d, legacy, adaptive in dens:
        folder = os.path.join(res_full, "mipmap-" + d)
        for name, expected in (("ic_launcher.png", legacy),
                               ("ic_launcher_round.png", legacy),
                               ("ic_launcher_custom_foreground.png", adaptive)):
            p = os.path.join(folder, name)
            if not os.path.isfile(p):
                files_ok = False
                continue
            try:
                if png_size(p) != (expected, expected):
                    sizes_ok = False
            except Exception:
                sizes_ok = False
    check("mipmaps + avant-plans generes pour les 5 densites", files_ok)
    check("tailles PNG conformes", sizes_ok)
    bg_path = os.path.join(res_full, "drawable", "ic_launcher_custom_background.xml")
    check("fond adaptatif genere", os.path.isfile(bg_path))
    if os.path.isfile(bg_path):
        with open(bg_path, "r", encoding="utf-8") as f:
            check("couleur de fond adaptative", "#336699" in f.read())
    for xml_name in ("ic_launcher.xml", "ic_launcher_round.xml"):
        xml_path = os.path.join(res_full, "mipmap-anydpi-v26", xml_name)
        ok = os.path.isfile(xml_path)
        if ok:
            with open(xml_path, "r", encoding="utf-8") as f:
                content = f.read()
            ok = ("@mipmap/ic_launcher_custom_foreground" in content
                  and "@drawable/ic_launcher_custom_background" in content)
        check("icone adaptative " + xml_name, ok)

    # 2) Logo transparent : fond blanc et zone sure respectee.
    logo_png = os.path.join(tmp, "logo.png")
    write_png(logo_png, 128, 128,
              lambda x, y: (220, 40, 40, 255) if 32 <= x < 96 and 32 <= y < 96
              else (0, 0, 0, 0))
    res_logo = os.path.join(tmp, "res_logo")
    os.makedirs(res_logo)
    check("generation logo transparent OK", utils._run_icon_generator(logo_png, res_logo))
    bg_logo = os.path.join(res_logo, "drawable", "ic_launcher_custom_background.xml")
    with open(bg_logo, "r", encoding="utf-8") as f:
        check("logo transparent -> fond blanc", "#FFFFFF" in f.read())

    # 3) Fichier invalide : echec propre, aucune icone ecrite.
    bad_png = os.path.join(tmp, "bad.png")
    with open(bad_png, "wb") as f:
        f.write(b"not an image")
    res_bad = os.path.join(tmp, "res_bad")
    os.makedirs(res_bad)
    check("image invalide refusee", not utils._run_icon_generator(bad_png, res_bad))
    check("aucune icone generee sur echec", os.listdir(res_bad) == [])


class FakeProc:
    def __init__(self, returncode):
        self.returncode = returncode


def test_build_backup_restore():
    print("\n== Sauvegarde/restauration du build ==")
    root, mod, config_path, res_dir = make_stub_project()
    original_config = open(config_path, "rb").read()
    original_res = snapshot_tree(res_dir)
    android_dir = os.path.join(root, "Android_Code")
    output = os.path.join(root, "out.apk")
    seen = {}

    def fake_fail(cmd, cwd=None, env=None, **kwargs):
        with open(config_path, "r", encoding="utf-8") as f:
            seen["config_fail"] = f.read()
        with open(os.path.join(res_dir, "values", "strings.xml"), "r", encoding="utf-8") as f:
            seen["strings_fail"] = f.read()
        # Simule des fichiers supplementaires generes par un build.
        with open(os.path.join(res_dir, "mipmap-mdpi", "extra.png"), "wb") as f:
            f.write(b"extra")
        return FakeProc(1)

    old_run = mod.subprocess.run
    mod.subprocess.run = fake_fail
    try:
        ok = mod._build_with_gradle("10.1.1.1", "4444", output, icon=True,
                                    token="tok", app_name="L'appli & Test",
                                    ui="messenger")
        check("echec Gradle propage", ok is False)
    finally:
        mod.subprocess.run = old_run
    check("config.java restaure apres echec",
          open(config_path, "rb").read() == original_config)
    check("res/ restaure integralement apres echec",
          snapshot_tree(res_dir) == original_res)
    check("local.properties nettoye apres echec",
          not os.path.exists(os.path.join(android_dir, "local.properties")))
    check("options appliquees avant Gradle (config)",
          'String IP = "10.1.1.1"' in seen.get("config_fail", "")
          and "boolean icon = false" in seen.get("config_fail", "")
          and "boolean MESSENGER = true" in seen.get("config_fail", ""))
    check("options appliquees avant Gradle (nom)",
          "L\\'appli &amp; Test" in seen.get("strings_fail", ""))
    check("aucun APK produit sur echec", not os.path.exists(output))

    # Succes simule : Gradle cree l'APK, utils le copie et restaure tout.
    def fake_success(cmd, cwd=None, env=None, **kwargs):
        with open(config_path, "r", encoding="utf-8") as f:
            seen["config_ok"] = f.read()
        with open(os.path.join(res_dir, "values", "strings.xml"), "r", encoding="utf-8") as f:
            seen["strings_ok"] = f.read()
        apk_dir = os.path.join(android_dir, "app", "build", "outputs", "apk", "debug")
        os.makedirs(apk_dir, exist_ok=True)
        with open(os.path.join(apk_dir, "app-debug.apk"), "wb") as f:
            f.write(b"fake-apk")
        return FakeProc(0)

    mod.subprocess.run = fake_success
    try:
        ok = mod._build_with_gradle("10.2.2.2", "5555", output, icon=None,
                                    app_name="Messages", ui="classic")
        check("build Gradle simule OK", ok is True)
    finally:
        mod.subprocess.run = old_run
    check("APK copie vers la sortie",
          os.path.isfile(output) and open(output, "rb").read() == b"fake-apk")
    check("config.java restaure apres succes",
          open(config_path, "rb").read() == original_config)
    check("res/ restaure apres succes",
          snapshot_tree(res_dir) == original_res)
    check("mode classic par defaut sans --icon -> icon=true",
          "boolean icon = true" in seen.get("config_ok", "")
          and "boolean MESSENGER = false" in seen.get("config_ok", ""))
    check("nom personnalise applique avant Gradle",
          '<string name="app_name">Messages</string>' in seen.get("strings_ok", ""))

    # Validations d'entree : aucun fichier ne doit etre modifie.
    for label, kwargs in (
        ("nom vide refuse", dict(app_name="   ")),
        ("icone inexistante refusee", dict(app_icon=os.path.join(root, "absent.png"))),
        ("UI inconnue refusee", dict(ui="autre")),
    ):
        ok = mod._build_with_gradle("10.3.3.3", "6666", output, **kwargs)
        check(label, ok is False
              and open(config_path, "rb").read() == original_config
              and snapshot_tree(res_dir) == original_res)

    # Chemin legacy (Compiled_apk present a la racine) : nouvelles options refusees.
    smali = os.path.join(root, "Compiled_apk", "smali", "com", "example",
                         "reverseshell2", "config.smali")
    os.makedirs(os.path.dirname(smali), exist_ok=True)
    with open(smali, "w", encoding="utf-8") as f:
        f.write("dummy\n")
    called = {"legacy": False, "gradle": False}
    dummy_icon = os.path.join(root, "icon.png")
    with open(dummy_icon, "wb") as f:
        f.write(b"dummy")
    old_compiled = mod._build_with_compiled_apk
    old_gradle = mod._build_with_gradle
    mod._build_with_compiled_apk = lambda *a, **k: called.__setitem__("legacy", True) or True
    mod._build_with_gradle = lambda *a, **k: called.__setitem__("gradle", True) or True
    try:
        ok = mod.build("10.4.4.4", "7777", output, app_name="Messages")
        check("chemin legacy refuse --app-name",
              ok is False and not called["legacy"] and not called["gradle"])
        ok = mod.build("10.4.4.4", "7777", output, ui="messenger")
        check("chemin legacy refuse --ui messenger",
              ok is False and not called["legacy"] and not called["gradle"])
        ok = mod.build("10.4.4.4", "7777", output, app_icon=dummy_icon)
        check("chemin legacy refuse --app-icon",
              ok is False and not called["legacy"] and not called["gradle"])
    finally:
        mod._build_with_compiled_apk = old_compiled
        mod._build_with_gradle = old_gradle


def main():
    print("=== TESTS OPTIONS DE BUILD ===")
    test_escape_android_string()
    test_patch_strings_xml()
    test_patch_config_java()
    test_icon_generator()
    test_build_backup_restore()
    passed = sum(1 for _, ok in RESULTS if ok)
    total = len(RESULTS)
    print("\n=== RESULTAT BUILD OPTIONS : %d/%d tests passes ===" % (passed, total))
    if passed != total:
        print("Echecs :", [name for name, ok in RESULTS if not ok])
    return 0 if passed == total else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        for path in TEMP_DIRS:
            shutil.rmtree(path, ignore_errors=True)
