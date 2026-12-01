"""Premiere als koppeling (stap 2, app/premiere.py): het omzetten naar het transcriptformaat van Premiere, de
taalcodes, vaste UUID's voor sprekers, de instellingen per herkomst, nooit een bestand overschrijven dat de app niet
schreef of dat veranderde, en de aansluiting in serve.py (toevoegen met +, hooguit één, de export na een transcriptie).

Draaien: uv run --no-project --with pynacl --with requests --with numpy python -B tests/test_premiere.py
"""
import json
import re
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, "app")
_kr = types.ModuleType("keyring")
_kr.get_password = lambda *a: None
_kr.set_password = lambda *a: None
_kr.delete_password = lambda *a: None
sys.modules["keyring"] = _kr
for name in ("mlx", "mlx_whisper", "torch", "webview"):
    if name not in sys.modules:
        try:
            __import__(name)
        except Exception:
            sys.modules[name] = types.ModuleType(name)
import transcribe  # noqa: E402
import transcript as model  # noqa: E402

transcribe.L = lambda nl, en: nl
transcribe.print = lambda *a, **k: None
tmp = Path(tempfile.mkdtemp())
transcribe.CONFIG_PATH = tmp / "support" / "config.json"
transcribe.TRANSCRIPTS_DIR = tmp / "support" / "transcripts"
transcribe.WAVES_DIR = tmp / "support" / "waves"
transcribe.SIDECARS_FILE = tmp / "support" / "sidecars.json"
transcribe.LOCAL_INDEX = tmp / "support" / "local-files.json"

import base  # noqa: E402
import connectors  # noqa: E402
import items  # noqa: E402
import local_files  # noqa: E402
import premiere  # noqa: E402
import settings  # noqa: E402

base.print = local_files.base.print = lambda *a, **k: None
fails = 0
UUID4 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def check(name, cond, detail=""):
    global fails
    fails += not cond
    print(("OK   " if cond else "FOUT ") + name + (f"  [{detail}]" if detail and not cond else ""))


def doc(language="nl", **source):
    return {"format": "local-transcribe", "version": 1, "language": language,
            "source": {"connector": "local", "fingerprint": "abc123", **source},
            "speakers": [{"id": "1", "name": "Anna"}, {"id": "2", "name": "Spreker 2"}],
            "segments": [
                {"start": 1200, "end": 2240, "speaker": "2", "words": [["Hoe", 1200, 1420, 0.98], ["begon", 1420, 1800, 0.97], ["het?", 1800, 2240, 1.2]]},
                {"start": 3900, "end": 5150, "speaker": "1", "text": "Met een oude camera,",
                 "words": [["Met", 3900, 4120, 0.99], ["een", 4120, 4260, 0.99], ["oude", 4260, 4600, 0.96], ["camera", 4600, 5150, 0.93]]},
                {"start": 6000, "end": 7000, "speaker": "1", "text": "Op zolder."},
                {"start": 7000, "end": 7100, "speaker": "2", "words": []},
            ]}


# --- omzetten ---
out = premiere.convert(doc())
check("taal: nl wordt nl-nl", out["language"] == "nl-nl" and all(s["language"] == "nl-nl" for s in out["segments"]))
check("lege blokken vallen weg", len(out["segments"]) == 3)
check("woorden met tijd in seconden", out["segments"][0]["words"][1] == {
    "confidence": 0.97, "duration": 0.38, "eos": False, "start": 1.42, "tags": [], "text": "begon", "type": "word"})
check("zekerheid niet boven 1", out["segments"][0]["words"][2]["confidence"] == 1.0)
check("zinseinde na vraagteken", out["segments"][0]["words"][2]["eos"] is True)
check("afwijkende tekst met evenveel woorden neemt hun tijden over",
      [w["text"] for w in out["segments"][1]["words"]] == ["Met", "een", "oude", "camera,"]
      and out["segments"][1]["words"][3]["start"] == 4.6)
check("tekst zonder woorden over het blok verdeeld",
      [w["text"] for w in out["segments"][2]["words"]] == ["Op", "zolder."] and out["segments"][2]["words"][0]["start"] == 6.0
      and out["segments"][2]["words"][1]["eos"] is True)
check("blok: begin en duur", out["segments"][0]["start"] == 1.2 and out["segments"][0]["duration"] == 1.04)
check("sprekers: UUID versie 4 en de naam", all(UUID4.match(s["id"]) for s in out["speakers"])
      and {s["name"] for s in out["speakers"]} == {"Anna", "Spreker 2"})
check("sprekers: alleen wie iets zegt, en de blokken verwijzen ernaar",
      {s["speaker"] for s in out["segments"]} == {s["id"] for s in out["speakers"]})
again = premiere.convert(doc())
check("dezelfde spreker en media: dezelfde UUID", again["speakers"] == out["speakers"])
other = premiere.convert(doc(fingerprint="ander"))
check("andere media: andere UUID", other["speakers"][0]["id"] != out["speakers"][0]["id"])
check("alleen de velden van het schema", set(out) == {"language", "segments", "speakers"}
      and set(out["segments"][0]) == {"duration", "language", "speaker", "start", "words"})
check("Engels: standaard en-us, of en-gb als gekozen",
      premiere.convert(doc("en"))["language"] == "en-us" and premiere.convert(doc("en"), "en-gb")["language"] == "en-gb")
check("onbekende taal voor Premiere: ??-??", premiere.convert(doc("uk"))["language"] == "??-??"
      and premiere.convert(doc(""))["language"] == "??-??")
check("een taal met regio: alleen de taal telt", premiere.language_code("tr-TR") == "tr-tr")
try:
    premiere.convert(dict(doc(), segments=[]))
    check("zonder tekst: ValueError", False)
except ValueError:
    check("zonder tekst: ValueError", True)
check("het bewijs van 1 december staat in de module", "Import › Import transcript…" in Path("app/premiere.py").read_text())

# --- de koppeling ---
check("export is een capability met een functie", "export" in connectors.CAPABILITIES and connectors.FORM["export"] == ("export",))
module = connectors.load("premiere")
check("premiere heeft de vaste vorm", module is premiere and "premiere" in settings.INTEGRATIONS)
instance = settings.add_integration("premiere")
check("standaard aan, voor lokaal en Iconik, Engels als en-us",
      settings.get("premiere.enabled", instance) and settings.get("premiere.local", instance)
      and settings.get("premiere.iconik", instance) and settings.get("premiere.english", instance) == "en-us")

folder = tmp / "media"
folder.mkdir()
spot = folder / "clip"
result = connectors.call(instance, "export", doc=doc(), base_path=str(spot), origin="local")
target = folder / "clip.premiere.json"
check("schrijft clip.premiere.json", result == {"state": "written", "path": str(target)} and target.is_file())
written = json.loads(target.read_text())
check("het bestand is de omzetting", written == premiere.convert(doc()))
check("genoteerd in sidecars.json", str(target) in json.loads(transcribe.SIDECARS_FILE.read_text()))
check("geen tijdelijk bestand achtergelaten", not list(folder.glob(".*.tmp")))
result = connectors.call(instance, "export", doc=doc("en"), base_path=str(spot), origin="local")
check("een eigen, onveranderd bestand wordt bijgewerkt", result["state"] == "written"
      and json.loads(target.read_text())["language"] == "en-us")
target.write_text(target.read_text().replace("en-us", "en-gb"))
result = connectors.call(instance, "export", doc=doc(), base_path=str(spot), origin="local")
check("een veranderd bestand blijft staan", result["state"] == "kept" and "en-gb" in target.read_text())
foreign = folder / "eigen.premiere.json"
foreign.write_text("{}")
result = connectors.call(instance, "export", doc=doc(), base_path=str(folder / "eigen"), origin="iconik")
check("een bestand dat de app niet schreef blijft staan", result["state"] == "kept" and foreign.read_text() == "{}")
result = connectors.call(instance, "export", doc=dict(doc(), segments=[]), base_path=str(folder / "leeg"), origin="local")
check("zonder tekst: niets geschreven", result["state"] == "empty" and not (folder / "leeg.premiere.json").exists())
settings.put("premiere.iconik", False, instance)
result = connectors.call(instance, "export", doc=doc(), base_path=str(folder / "asset"), origin="iconik")
check("Iconik uit: niets voor Iconik", result["state"] == "off" and not (folder / "asset.premiere.json").exists())
result = connectors.call(instance, "export", doc=doc(), base_path=str(folder / "los"), origin="local")
check("Iconik uit: lokaal gaat door", result["state"] == "written")
settings.put("premiere.iconik", True, instance)
settings.put("premiere.enabled", False, instance)
result = connectors.call(instance, "export", doc=doc(), base_path=str(folder / "uit"), origin="local")
check("helemaal uit: niets", result["state"] == "off" and not (folder / "uit.premiere.json").exists())
settings.put("premiere.enabled", True, instance)
locked = tmp / "op-slot"
locked.mkdir()
locked.chmod(0o500)
result = connectors.call(instance, "export", doc=doc(), base_path=str(locked / "clip"), origin="local")
locked.chmod(0o700)
check("kan niet schrijven: failed met een reden, geen uitzondering", result["state"] == "failed" and result.get("detail"))

# --- serve: toevoegen en de export na een transcriptie ---
import serve  # noqa: E402

serve.jobs_path = lambda: tmp / "support" / "jobs.json"
serve.print = lambda *a, **k: None
ICON = "data:image/png;base64,TEST"
serve.premiere_icon = lambda: ICON   # nooit in de echte /Applications kijken (op een Mac staat Premiere er misschien)
again = serve.add_integration(kind="premiere")
check("+ Premiere: hooguit één", again["ok"] is False and len(serve.premieres()) == 1)
check("+ onbekende soort geweigerd", serve.add_integration(kind="nextcloud")["ok"] is False)
check("Premiere telt niet als Iconik", serve.iconiks() == [] and serve.iconik_rows() == [])
check("de route geeft de soort door", 'r.first("kind")' in Path("app/serve.py").read_text())

media = tmp / "film" / "interview.mov"
media.parent.mkdir()
media.write_bytes(b"\0" * 4096)
item = local_files.remember(media)[0]
items.save_transcript(model.from_dict(doc()), item)
results = serve.export_transcript(item)
check("na een lokale transcriptie: naast het transcript", [r["state"] for r in results] == ["written"]
      and (media.parent / "interview.premiere.json").is_file())
check("de pijplijn roept de export aan na een klare opdracht",
      "auto_subtitles(job)\n            export_transcript(job.item)" in Path("app/serve.py").read_text())
check("opslaan in Refine roept de export aan", "save_to_iconik(item, transcribe.APP_VERSION)\n    export_transcript(item)"
      in Path("app/serve.py").read_text())

iconik_item = "iconik-a1b2c3:asset-1"
items.save_transcript(model.from_dict(doc(media=str(tmp / "film" / "weg.mov"))), iconik_item)
check("Iconik zonder bereikbare media: niets, geen fout", serve.export_transcript(iconik_item) == [])
storage = tmp / "isg" / "Camera A.mxf"
storage.parent.mkdir()
storage.write_bytes(b"\0" * 10)
items.save_transcript(model.from_dict(doc(media=str(storage))), iconik_item)
results = serve.export_transcript(iconik_item)
check("Iconik: naast de media op de opslag", [r["state"] for r in results] == ["written"]
      and (storage.parent / "Camera A.premiere.json").is_file())
check("zonder transcript op deze Mac: niets", serve.export_transcript("local:bestaatniet") == [])
# --- het venster: Instellingen › Integraties ---
rows = serve.integration_rows()
check("de lijst toont Premiere met de status en het icoon van deze Mac", rows == [
    {"id": instance, "type": "premiere", "name": "Premiere", "icon": ICON, "account": "aan"}], rows)
shown = serve.settings_data("iconik")
check("zonder Iconik opent de tab op Premiere", shown["extra"]["kind"] == "premiere" and shown["extra"]["instance"] == instance
      and {s["key"] for s in shown["settings"]} == {"premiere.enabled", "premiere.local", "premiere.iconik", "premiere.english"})
check("zonder Iconik: geen melding over de scanfilter", shown["extra"]["has_iconik"] is False)
saved = serve.apply_settings({"premiere.english": "en-gb"}, instance)
check("bewaren via het venster", saved["ok"] and settings.get("premiere.english", instance) == "en-gb")
saved = serve.apply_settings({"premiere.local": False})
check("bewaren zonder exemplaar: de enige Premiere", saved["ok"] and settings.get("premiere.local", instance) is False)
serve.apply_settings({"premiere.local": True, "premiere.english": "en-us"}, instance)
check("ongeldige waarde geweigerd", serve.apply_settings({"premiere.english": "fr-fr"}, instance)["ok"] is False)
settings.put("premiere.enabled", False, instance)
check("uit: de lijst zegt uit", serve.integration_rows()[0]["account"] == "uit")
settings.put("premiere.enabled", True, instance)

(media.parent / "interview.premiere.json").unlink()
started = serve.premiere_backfill()
for _ in range(100):
    if not serve.backfill["running"]:
        break
    import time
    time.sleep(0.05)
check("Maak ze nu: wat ontbreekt komt erbij", started["ok"] and (media.parent / "interview.premiere.json").is_file()
      and serve.backfill["written"] == 1 and serve.backfill["done"])
check("Maak ze nu: wat er al staat wordt overgeslagen", serve.backfill["skipped"] >= 1)

check("het venster kiest Premiere bij het gekozen exemplaar",
      'key.startsWith("premiere.")' in Path("app/settings.html").read_text())
check("het eigen teken voor als Premiere niet op de Mac staat", "PREMIERE = '<span class=\"ico pr\">" in Path("app/settings.html").read_text())
removed = serve.remove_integration(instance)
check("− Premiere: weg, zonder iets van Iconik te doen", removed == {"ok": True, "note": ""} and serve.premieres() == [])
check("na verwijderen: wat er al stond blijft staan", (media.parent / "interview.premiere.json").is_file())
check("na verwijderen: geen export meer", serve.export_transcript(item) == [])
check("Maak ze nu zonder Premiere: geweigerd", serve.premiere_backfill()["ok"] is False)
# --- het icoon van de Premiere op deze Mac ---
import plistlib  # noqa: E402
import platform_mac  # noqa: E402
import system  # noqa: E402

apps = tmp / "Applications"
for folder, name in (("Adobe Premiere 2026", "Adobe Premiere 2026"), ("Adobe Premiere (Beta)", "Adobe Premiere (Beta)")):
    contents = apps / folder / f"{name}.app" / "Contents"
    (contents / "Resources").mkdir(parents=True)
    (contents / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIconFile": "Premiere"}))
    (contents / "Resources" / "Premiere.icns").write_bytes(b"icns")
calls = []
real_run = platform_mac.subprocess.run


def fake_run(args, **kwargs):
    calls.append(args)
    Path(args[args.index("--out") + 1]).write_bytes(b"\x89PNG")
    return types.SimpleNamespace(returncode=0)


platform_mac.subprocess.run = fake_run
icon = platform_mac.installed_app_icon("Adobe Premiere*", roots=apps)
platform_mac.subprocess.run = real_run
check("icoon: uit de app zelf, via sips, als PNG", icon == "data:image/png;base64,iVBORw==" and calls
      and calls[0][0] == "sips" and calls[0][-3].endswith("Adobe Premiere 2026.app/Contents/Resources/Premiere.icns"), calls)
check("icoon: niet uit de Beta", all("Beta" not in " ".join(c) for c in calls))
check("icoon: zonder Premiere op de Mac geen icoon", platform_mac.installed_app_icon("Bestaat Niet*", roots=apps) is None)
check("icoon: via system, onder een vaste naam", "installed_app_icon" in system.NAMES and system.installed_app_icon is platform_mac.installed_app_icon)
check("icoon: het venster valt terug op het eigen teken", "const premiereLogo = (icon, big) => icon ? logo(icon, big)" in Path("app/settings.html").read_text())

check("premiere.py gaat mee in een code-update", '"premiere.py"' in Path("tools/make_manifest.py").read_text())

print("ALLES OK" if not fails else f"{fails} FOUT(EN)")
sys.exit(1 if fails else 0)
