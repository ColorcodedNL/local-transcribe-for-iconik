"""Premiere als koppeling (stap 2 van het Premiere-plan). Adobe noemt het programma sinds versie 26.0 (januari 2026)
Premiere, niet meer Premiere Pro; de app volgt die naam. Bij elk klaar of in Refine opgeslagen transcript komt
er een bestand in het transcriptformaat van Premiere bij: naast het transcript voor lokale bestanden, naast de
media op de opslag voor Iconik-assets. In Premiere: clip in de Source Monitor, Text-paneel › Transcript › … ›
Import › Import transcript… (in de aankondiging van 2025 heette dat Import Static Transcript). Het formaat is van Adobe (augustus 2025, schema
https://schemas.adobe.com/transcript/v1.0.0); de probe van 1 december bewees dat Premiere het zo inleest.

Geen bron: alleen de capability export. Hooguit één exemplaar (serve.add_integration). De app bepaalt waar het
bestand komt (een pad zonder achtervoegsel); deze module zet het om en schrijft. Een bestand dat de app niet zelf
schreef, of dat sindsdien veranderde, blijft altijd staan (sidecars.json, zoals bij transcripten en ondertitels).
"""
import json
import os
import uuid
from pathlib import Path

import base
import settings
import subtitles

NAME = "premiere"
TITLE = ("Premiere", "Premiere")
CAPABILITIES = ("export",)
SUFFIX = ".premiere.json"

S = settings.Setting
SETTINGS = (
    S("premiere.enabled", "bool", True,
      ("Maak bij elke transcriptie een Premiere-bestand", "Make a Premiere file with every transcription"),
      ("clip.premiere.json naast het transcript. Ook na opslaan in Refine.",
       "clip.premiere.json next to the transcript. Also after saving in Refine.")),
    S("premiere.local", "bool", True, ("Lokale bestanden", "Local files")),
    S("premiere.iconik", "bool", True, ("Iconik-assets", "Iconik assets"),
      ("Naast de media op de opslag, als deze Mac erbij kan.", "Next to the media on the storage, when this Mac can reach it.")),
    S("premiere.english", "choice", "en-us", ("Engels als", "English as"),
      ("Premiere kent Amerikaans en Brits Engels; Whisper maakt geen onderscheid.",
       "Premiere has American and British English; Whisper does not tell them apart."),
      choices=("en-us", "en-gb")),
)

# Whisper-taalcode naar de taalcodes die Premiere kent (de lijst in het schema); de rest wordt "??-??".
LANGUAGES = {
    "en": "en-us", "nl": "nl-nl", "de": "de-de", "fr": "fr-fr", "es": "es-es", "it": "it-it", "pt": "pt-pt",
    "ru": "ru-ru", "ja": "ja-jp", "ko": "ko-kr", "zh": "cmn-hans", "hi": "hi-in", "no": "nb-no", "nb": "nb-no",
    "sv": "sv-se", "da": "da-dk", "id": "id-id", "th": "th-th", "vi": "vi-vn", "ms": "ms-my", "tr": "tr-tr",
    "pl": "pl-pl", "tl": "fil-ph", "te": "te-in", "ml": "ml-in", "pa": "pa-in",
}
END = (".", "?", "!", "…")
NAMESPACE = uuid.UUID("6d3c1b4e-2f0a-4c55-9a51-6c6f63616c74")   # vast: dezelfde spreker krijgt elke keer dezelfde UUID

_host = None


def start(the_host):
    global _host
    _host = the_host


def status(instance):
    return {"connected": True}


def language_code(language, english="en-us"):
    code = (language or "").lower().split("-")[0]
    if code == "en":
        return english if english in ("en-us", "en-gb") else "en-us"
    return LANGUAGES.get(code, "??-??")


def speaker_uuid(key, speaker_id):
    """Een vaste UUID per spreker en media, in de vorm van versie 4 die de spec vraagt."""
    return str(uuid.UUID(bytes=uuid.uuid5(NAMESPACE, f"{key}\0{speaker_id}").bytes, version=4))


def words_of(segment):
    """(tekst, begin ms, eind ms, zekerheid) per woord. De woorden zijn leidend: Refine stelt ze bij elke wijziging
    opnieuw af. Een afwijkende tekst met evenveel woorden neemt hun tijden over (een transcript uit Iconik); zonder
    woorden wordt de tekst gelijkmatig over het blok verdeeld, zoals subtitles._words."""
    words = [(part, int(w[1]), max(int(w[1]), int(w[2])), float(w[3]) if len(w) > 3 else 1.0)
             for w in segment.get("words") or [] for part in str(w[0]).split()]
    text = (segment.get("text") or "").split()
    if words and text and len(text) == len(words):
        return [(t, s, e, c) for t, (_, s, e, c) in zip(text, words)]
    if words:
        return words
    total = sum(len(p) for p in text)
    if not total:
        return []
    out, at, span = [], float(segment.get("start") or 0), max(0, int(segment.get("end") or 0) - int(segment.get("start") or 0))
    for part in text:
        step = span * len(part) / total
        out.append((part, int(at), int(at + step), 1.0))
        at += step
    return out


def convert(doc, english="en-us"):
    """Een transcript (dict van het eigen model) als dict in het formaat van Premiere. ValueError als er geen tekst is."""
    language = language_code(doc.get("language"), english)
    source = doc.get("source") or {}
    key = source.get("fingerprint") or source.get("asset_id") or source.get("media") or source.get("title") or ""
    names = {str(s.get("id")): s.get("name") or str(s.get("id")) for s in doc.get("speakers") or []}
    used, segments = {}, []
    for segment in doc.get("segments") or []:
        words = words_of(segment)
        if not words:
            continue
        sid = str(segment.get("speaker"))
        used.setdefault(sid, speaker_uuid(key, sid))
        start = min(int(segment.get("start") or 0), words[0][1]) / 1000
        end = max(int(segment.get("end") or 0), words[-1][2]) / 1000
        segments.append({
            "duration": round(end - start, 3),
            "language": language,
            "speaker": used[sid],
            "start": round(start, 3),
            "words": [{
                "confidence": round(min(1.0, max(0.0, score)), 3),
                "duration": round((e - s) / 1000, 3),
                "eos": text.rstrip("\"'”’)»").endswith(END),
                "start": round(s / 1000, 3),
                "tags": [],
                "text": text,
                "type": "word",
            } for text, s, e, score in words],
        })
    if not segments:
        raise ValueError("geen tekst")
    speakers = [{"id": u, "name": names.get(sid) or f"{base.L('Spreker', 'Speaker')} {sid}"} for sid, u in used.items()]
    return {"language": language, "segments": segments, "speakers": speakers}


def _setting(instance, key):
    return _host.setting(instance, key) if _host is not None else settings.get(key, instance)


def wanted(instance, origin):
    """Moet dit exemplaar voor een transcript van deze herkomst ("local" of "iconik") een bestand maken?"""
    if not _setting(instance, "premiere.enabled"):
        return False
    return bool(_setting(instance, "premiere.iconik" if origin == "iconik" else "premiere.local"))


def target_path(base_path):
    return Path(str(base_path) + SUFFIX)


def export(instance, doc, base_path, origin):
    """Schrijft het Premiere-bestand bij base_path (een pad zonder achtervoegsel). Geeft {"state", "path"}:
    "written", "off" (staat uit voor deze herkomst), "empty" (geen tekst), "kept" (een bestand dat de app niet
    schreef of dat veranderde) of "failed" (met "detail")."""
    target = target_path(base_path)
    if not wanted(instance, origin):
        return {"state": "off", "path": str(target)}
    try:
        data = convert(doc, _setting(instance, "premiere.english"))
    except ValueError:
        return {"state": "empty", "path": str(target)}
    try:
        if target.exists() and not subtitles.unchanged(target, base.SIDECARS_FILE):
            return {"state": "kept", "path": str(target)}
        raw = (json.dumps(data, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f".{target.name}.tmp")
        try:
            temp.write_bytes(raw)
            os.replace(temp, target)
        except BaseException:
            try:
                temp.unlink()
            except OSError:
                pass
            raise
        subtitles.record(target, raw, base.SIDECARS_FILE)
    except OSError as error:
        return {"state": "failed", "path": str(target), "detail": f"{type(error).__name__}: {error.strerror or error}"}
    return {"state": "written", "path": str(target)}
