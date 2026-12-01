#!/usr/bin/env python3
"""Probe (Premiere stap 1): zet een transcript van Local Transcribe om naar het JSON-formaat dat Premiere Pro
importeert (Text-paneel › Transcript › … › Import › Import Static Transcript). Alleen de standaardbibliotheek.

    python3 tools/premiere_probe.py clip.transcript.json [uit.json]

Zonder uitvoernaam komt het bestand naast de invoer als clip.premiere.json. Wordt een vaste export in de app
zodra de import in Premiere werkt; daarna gaat deze probe weg.
"""
import json
import sys
import uuid
from pathlib import Path

# Whisper-taalcode naar de taalcodes die Premiere kent; de rest wordt "??-??" (onbekend voor Premiere).
LANGUAGES = {
    "en": "en-us", "nl": "nl-nl", "de": "de-de", "fr": "fr-fr", "es": "es-es", "it": "it-it", "pt": "pt-pt",
    "ru": "ru-ru", "ja": "ja-jp", "ko": "ko-kr", "zh": "cmn-hans", "hi": "hi-in", "no": "nb-no", "nb": "nb-no",
    "sv": "sv-se", "da": "da-dk", "id": "id-id", "th": "th-th", "vi": "vi-vn", "ms": "ms-my", "tr": "tr-tr",
    "pl": "pl-pl", "tl": "fil-ph", "te": "te-in", "ml": "ml-in", "pa": "pa-in",
}
END = (".", "?", "!", "…")
NAMESPACE = uuid.UUID("6d3c1b4e-2f0a-4c55-9a51-6c6f63616c74")


def speaker_uuid(key, speaker_id):
    """Vaste UUID per spreker en media, in de vorm van versie 4 die de spec vraagt: dezelfde bij elke export."""
    return str(uuid.UUID(bytes=uuid.uuid5(NAMESPACE, f"{key}\0{speaker_id}").bytes, version=4))


def words_of(segment):
    """(tekst, begin ms, eind ms, zekerheid) per woord. De woorden zijn leidend (Refine stelt ze bij elke
    wijziging opnieuw af); een afwijkende tekst met evenveel woorden neemt hun tijden over; zonder woorden
    wordt de tekst gelijkmatig over het blok verdeeld."""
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
    out, at, span = [], float(segment["start"]), max(0, segment["end"] - segment["start"])
    for part in text:
        step = span * len(part) / total
        out.append((part, int(at), int(at + step), 1.0))
        at += step
    return out


def convert(data):
    if data.get("format") != "local-transcribe" or data.get("version") != 1:
        raise ValueError("geen transcript van Local Transcribe, versie 1")
    language = LANGUAGES.get((data.get("language") or "").lower(), "??-??")
    source = data.get("source") or {}
    key = source.get("fingerprint") or source.get("asset_id") or source.get("media") or ""
    names = {str(s["id"]): s.get("name") or str(s["id"]) for s in data.get("speakers") or []}
    used, segments = {}, []
    for segment in data.get("segments") or []:
        words = words_of(segment)
        if not words:
            continue
        sid = str(segment.get("speaker"))
        used.setdefault(sid, speaker_uuid(key, sid))
        start = min(segment["start"], words[0][1]) / 1000
        end = max(segment["end"], words[-1][2]) / 1000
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
        raise ValueError("het transcript heeft geen tekst")
    speakers = [{"id": u, "name": names.get(sid) or f"Spreker {sid}"} for sid, u in used.items()]
    return {"language": language, "segments": segments, "speakers": speakers}


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    source = Path(sys.argv[1])
    target = Path(sys.argv[2]) if len(sys.argv) > 2 else source.with_name(
        source.name.replace(".transcript.json", "") + ".premiere.json")
    result = convert(json.loads(source.read_text(encoding="utf-8")))
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    words = sum(len(s["words"]) for s in result["segments"])
    print(f"{target}: {len(result['segments'])} blokken, {words} woorden, "
          f"{len(result['speakers'])} sprekers, taal {result['language']}")


if __name__ == "__main__":
    main()
