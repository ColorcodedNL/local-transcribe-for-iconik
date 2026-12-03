"""De correctielijst: vaste vervangingen (fout -> goed) die na een transcriptie op de woorden worden toegepast,
bijvoorbeeld "Univee" -> "Univé". Dezelfde regels als zoeken en vervangen in Refine (refine.html: findRegex,
replaceIn en retime), zodat een vervanging in de app en in de lijst hetzelfde doet; tests/replace_cases.json
houdt ze gelijk (tests/test_vocabulary.py en tests/test_refine_find.py lezen allebei die tabel).

- Hele woorden (standaard aan): niet midden in een langer woord. Letters en cijfers tellen als woord, leestekens
  niet, dus "Univee," treft "Univee" en de komma blijft staan.
- Hoofdlettergevoelig (standaard uit).
- Een zin over meerdere woorden mag ("uni vee" -> "Univé"), binnen één segment.
- Woorden die blijven houden hun tijd; een nieuw woord krijgt de tijd van wat het vervangt (een zin van twee
  woorden naar één: van het begin van het eerste tot het eind van het laatste) en geldt als zeker (score 1).

Alleen de standaardbibliotheek, net als transcript.py.
"""
import re
from dataclasses import dataclass

import transcript as tmodel


@dataclass
class Entry:
    wrong: str
    right: str
    case: bool = False      # hoofdlettergevoelig
    whole: bool = True      # alleen hele woorden


def _spaces(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def pattern(entry):
    """De reguliere expressie van een regel, of None voor een lege. Dezelfde als findRegex in refine.html:
    daar (?<![\\p{L}\\p{N}]) en (?![\\p{L}\\p{N}]), hier [^\\W_] (letters en cijfers, ook buiten ASCII)."""
    wrong = _spaces(entry.wrong)
    if not wrong:
        return None
    body = re.escape(wrong)
    if entry.whole:
        body = rf"(?<![^\W_]){body}(?![^\W_])"
    return re.compile(body, 0 if entry.case else re.IGNORECASE)


def retime(words, text, start, end):
    """Nieuwe tekst over de woorden leggen; een kopie van retime in refine.html (daar in seconden, hier in ms).
    Langste gemeenschappelijke reeks: gelijke woorden blijven, de stukken ertussen krijgen de tijd van wat ze
    vervangen, gelijk verdeeld."""
    toks = text.split(" ") if text else []
    old = words
    if not old:
        step = (end - start) / max(len(toks), 1)
        return [tmodel.Word(t, round(start + k * step), round(start + (k + 1) * step), 1.0) for k, t in enumerate(toks)]
    n, m = len(old), len(toks)
    lcs = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            lcs[i][j] = lcs[i + 1][j + 1] + 1 if old[i].text == toks[j] else max(lcs[i + 1][j], lcs[i][j + 1])
    ops, i, j = [], 0, 0
    while i < n and j < m:
        if old[i].text == toks[j]:
            ops.append("="); i += 1; j += 1  # noqa: E702
        elif lcs[i + 1][j] >= lcs[i][j + 1]:
            ops.append("-"); i += 1  # noqa: E702
        else:
            ops.append("+"); j += 1  # noqa: E702
    ops += ["-"] * (n - i) + ["+"] * (m - j)
    out, i, j = [], 0, 0
    run = None   # (i0, j0) zolang er woorden vervangen worden

    def flush():
        if run is None:
            return
        i0, j0 = run
        if j <= j0:
            return
        frm = old[i0].start if i > i0 else (old[i0 - 1].end if i0 > 0 else start)
        to = old[i - 1].end if i > i0 else (old[i0].start if i0 < n else end)
        step = max(to - frm, 0) / (j - j0)
        for k in range(j0, j):
            out.append(tmodel.Word(toks[k], round(frm + (k - j0) * step), round(frm + (k - j0 + 1) * step), 1.0))

    for op in ops:
        if op == "=":
            flush(); run = None  # noqa: E702
            w = old[i]
            out.append(tmodel.Word(w.text, w.start, w.end, w.score))
            i += 1; j += 1  # noqa: E702
            continue
        if run is None:
            run = (i, j)
        if op == "-":
            i += 1
        else:
            j += 1
    flush()
    return out


def replace_text(text, entries):
    """De tekst met alle regels toegepast, na elkaar in de volgorde van de lijst. Geeft (tekst, aantal)."""
    count = 0
    for entry in entries:
        rx = pattern(entry)
        if rx is None:
            continue
        right = _spaces(entry.right)
        text, n = rx.subn(lambda _m: right, text)
        count += n
    return _spaces(text), count


def apply_segment(segment, entries):
    """Past de regels toe op één segment. Geeft het aantal vervangingen; 0 laat het segment ongemoeid."""
    display = segment.display_text()
    new, count = replace_text(display, entries)
    if not count or new == display:
        return count
    if segment.text or not segment.words:
        segment.text = new
    else:
        segment.words = retime(segment.words, new, segment.start, segment.end)
        segment.text = ""
    if segment.words:
        segment.start = min(segment.start, segment.words[0].start)
        segment.end = max(segment.end, segment.words[-1].end)
    return count


def apply(doc, entries):
    """Past de regels toe op een heel transcript. Geeft het aantal vervangingen. Een segment dat leeg raakt
    blijft weg."""
    total = 0
    for segment in doc.segments:
        total += apply_segment(segment, entries)
    doc.segments = [s for s in doc.segments if s.words or s.text.strip()]
    return total
