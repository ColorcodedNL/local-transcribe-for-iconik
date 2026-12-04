"""De correctielijst: vaste vervangingen (fout -> goed) die na een transcriptie op de woorden worden toegepast,
bijvoorbeeld "Kafee" -> "Café". Dezelfde regels als zoeken en vervangen in Refine (refine.html: findRegex,
replaceIn en retime), zodat een vervanging in de app en in de lijst hetzelfde doet; tests/replace_cases.json
houdt ze gelijk (tests/test_vocabulary.py en tests/test_refine_find.py lezen allebei die tabel).

- Hele woorden (standaard aan): niet midden in een langer woord. Letters en cijfers tellen als woord, leestekens
  niet, dus "Kafee," treft "Kafee" en de komma blijft staan.
- Hoofdlettergevoelig (standaard uit).
- Een zin over meerdere woorden mag ("ka fee" -> "Café"), binnen één segment.
- Woorden die blijven houden hun tijd; een nieuw woord krijgt de tijd van wat het vervangt (een zin van twee
  woorden naar één: van het begin van het eerste tot het eind van het laatste) en geldt als zeker (score 1).

Opslag (stap 4): de lijst staat in een JSON-bestand in de supportmap, en als iemand een gedeelde map koos ook als
local-transcribe-words.json in die map (Nextcloud, iCloud Drive, een netwerkschijf). Elke regel heeft een id, een
tijd en de Mac die hem veranderde; verwijderen laat een grafsteen achter. Samenvoegen gaat per regel: de nieuwste
wint, zodat twee Macs die tegelijk iets veranderen elkaars regels niet kwijtraken.

Alleen de standaardbibliotheek, net als transcript.py.
"""
import csv
import io
import json
import os
import re
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field

import transcript as tmodel


@dataclass
class Entry:
    wrong: str
    right: str
    case: bool = False      # hoofdlettergevoelig
    whole: bool = True      # alleen hele woorden
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    modified: int = 0       # ms sinds 1970, voor het samenvoegen
    by: str = ""            # de Mac die de regel het laatst veranderde
    deleted: bool = False   # grafsteen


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


# --- opslag en samenvoegen (stap 4) ---

FORMAT = "local-transcribe-words"
VERSION = 1
SHARED_NAME = "local-transcribe-words.json"
MAX_TEXT = 200                      # tekens per kant van een regel
MAX_ENTRIES = 5000
TOMBSTONE_DAYS = 180                # een grafsteen ouder dan dit mag weg: elke Mac heeft hem dan al gezien


def now_ms():
    return int(time.time() * 1000)


def key(entry):
    """Twee regels met dezelfde fout-kant zijn dezelfde regel (hoofdletters tellen alleen als de regel dat zegt)."""
    wrong = _spaces(entry.wrong)
    return (wrong if entry.case else wrong.casefold(), entry.case, entry.whole)


def to_dict(entry):
    return {"id": entry.id, "wrong": entry.wrong, "right": entry.right, "case": entry.case, "whole": entry.whole,
            "modified": entry.modified, "by": entry.by, "deleted": entry.deleted}


def from_dict(data):
    """Een regel uit een bestand of van het venster, of None als hij niet deugt."""
    if not isinstance(data, dict):
        return None
    wrong, right = data.get("wrong", ""), data.get("right", "")
    if not isinstance(wrong, str) or not isinstance(right, str):
        return None
    wrong, right = _spaces(wrong), _spaces(right)
    deleted = data.get("deleted") is True
    if (not wrong and not deleted) or len(wrong) > MAX_TEXT or len(right) > MAX_TEXT:
        return None
    ident = data.get("id")
    if not isinstance(ident, str) or not re.fullmatch(r"[0-9A-Za-z_-]{1,64}", ident):
        ident = uuid.uuid4().hex
    modified = data.get("modified")
    modified = int(modified) if isinstance(modified, (int, float)) and not isinstance(modified, bool) and modified > 0 else 0
    by = data.get("by") if isinstance(data.get("by"), str) else ""
    return Entry(wrong, right, data.get("case") is True, data.get("whole") is not False, ident, modified, by[:100], deleted)


def newer(a, b):
    """De regel die wint als twee Macs dezelfde regel veranderden: de nieuwste; bij een gelijke tijd de grafsteen,
    daarna een vaste volgorde, zodat elke Mac hetzelfde kiest."""
    return max(a, b, key=lambda e: (e.modified, e.deleted, e.by, e.right, e.wrong))


def merge(*lists):
    """Voegt lijsten samen per id; de nieuwste versie van elke regel wint. Oude grafstenen vallen weg."""
    out = {}
    for entries in lists:
        for entry in entries or ():
            have = out.get(entry.id)
            out[entry.id] = entry if have is None else newer(have, entry)
    cutoff = now_ms() - TOMBSTONE_DAYS * 86400000
    kept = [e for e in out.values() if not (e.deleted and e.modified < cutoff)]
    return sorted(kept, key=lambda e: e.id)


def active(entries):
    """De regels die gelden, in de volgorde waarin ze worden toegepast: de langste fout-kant eerst (zodat
    "ka fee" voor "fee" komt), daarna op alfabet. Zo past elke Mac ze in dezelfde volgorde toe, hoe de lijst
    ook ontstond. Twee regels met dezelfde fout-kant (op twee Macs tegelijk toegevoegd): de nieuwste geldt."""
    best = {}
    for entry in entries:
        if entry.deleted or not _spaces(entry.wrong):
            continue
        k = key(entry)
        best[k] = entry if k not in best else newer(best[k], entry)
    return sorted(best.values(), key=lambda e: (-len(_spaces(e.wrong)), _spaces(e.wrong).casefold(), e.wrong, e.id))


class Unreadable(Exception):
    """Het bestand bestaat maar is geen correctielijst (nog half gesynct, of iets anders)."""


def read_file(path):
    """De regels uit een bestand. Een bestand dat er niet is geeft []; een kapot bestand geeft Unreadable."""
    try:
        raw = open(path, "rb").read()
    except FileNotFoundError:
        return []
    except OSError as error:
        raise Unreadable(str(error)) from error
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise Unreadable("geen JSON") from error
    if not isinstance(data, dict) or data.get("format") != FORMAT or not isinstance(data.get("entries"), list):
        raise Unreadable("geen correctielijst")
    if not isinstance(data.get("version"), int) or data["version"] > VERSION:
        raise Unreadable(f"versie {data.get('version')!r}")
    return [e for e in (from_dict(d) for d in data["entries"][:MAX_ENTRIES * 2]) if e is not None]


def write_file(path, entries):
    """Schrijft eerst naar een tijdelijk bestand in dezelfde map en zet het dan op zijn plek: een andere Mac
    (of de sync-dienst) ziet nooit een half bestand."""
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    body = json.dumps({"format": FORMAT, "version": VERSION, "entries": [to_dict(e) for e in entries]},
                      ensure_ascii=False, indent=1).encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".words-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(body)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Store:
    """De lijst van deze Mac: een kopie in de supportmap, en zo nodig het bestand in de gedeelde map.
    `folder` geeft de gedeelde map ("" voor geen), `who` de naam van deze Mac; allebei functies, zodat een
    andere instelling meteen geldt."""

    def __init__(self, local_path, folder=lambda: "", who=lambda: ""):
        self.local_path, self.folder, self.who = str(local_path), folder, who
        self.lock = threading.Lock()
        self.status = "local"

    def shared_path(self):
        folder = (self.folder() or "").strip()
        return os.path.join(folder, SHARED_NAME) if folder else ""

    def _sync(self, change=None):
        """Leest beide bestanden, voegt samen, past `change` toe en schrijft terug wat anders is. Zet
        self.status: "local" (geen gedeelde map), "shared" (gelukt), "offline" (map niet te bereiken),
        "unreadable" (het gedeelde bestand is kapot: niet overschreven)."""
        try:
            local = read_file(self.local_path)
        except Unreadable:
            local = []
        shared_path, shared, status = self.shared_path(), None, "local"
        if shared_path:
            if not os.path.isdir(os.path.dirname(shared_path)):
                status = "offline"
            else:
                try:
                    shared, status = read_file(shared_path), "shared"
                except Unreadable:
                    status = "unreadable"
        merged = merge(local, shared or [])
        if change is not None:
            merged = merge(merged, change(merged))
        if len(merged) > MAX_ENTRIES:
            raise ValueError("te veel regels")
        if [to_dict(e) for e in merged] != [to_dict(e) for e in merge(local)]:
            write_file(self.local_path, merged)
        if status == "shared" and [to_dict(e) for e in merged] != [to_dict(e) for e in merge(shared)]:
            try:
                write_file(shared_path, merged)
            except OSError:
                status = "offline"
        self.status = status
        return merged

    def entries(self):
        """Alle regels, ook de grafstenen (na samenvoegen met de gedeelde map)."""
        with self.lock:
            return self._sync()

    def rules(self):
        """De regels die gelden, in de volgorde van toepassen."""
        return active(self.entries())

    def save(self, data):
        """Een regel toevoegen of veranderen. `data`: wrong, right, case, whole en eventueel id. Bestaat er al een
        regel met dezelfde fout-kant, dan wordt die veranderd. Geeft de bewaarde regel, of None als hij niet deugt."""
        entry = from_dict({**(data if isinstance(data, dict) else {}), "deleted": False})
        if entry is None or entry.wrong == entry.right:   # verandert niets: niet bewaren
            return None
        given = isinstance(data.get("id"), str) and data["id"] == entry.id

        def change(entries):
            if not given:
                same = next((e for e in active(entries) if key(e) == key(entry)), None)
                if same is not None:
                    entry.id = same.id
            entry.modified, entry.by = max(now_ms(), 1 + max((e.modified for e in entries if e.id == entry.id),
                                                              default=0)), self.who()
            return [entry]
        with self.lock:
            self._sync(change)
        return entry

    def delete(self, ident):
        """Haalt een regel weg (een grafsteen). Geeft False als de regel er niet is."""
        found = []

        def change(entries):
            for e in entries:
                if e.id == ident and not e.deleted:
                    found.append(e)
                    return [Entry(e.wrong, e.right, e.case, e.whole, e.id, max(now_ms(), e.modified + 1),
                                  self.who(), True)]
            return []
        with self.lock:
            self._sync(change)
        return bool(found)

    def add_many(self, rows):
        """Regels uit een import. Een regel met een fout-kant die er al is, verandert die regel. Geeft
        (toegevoegd, veranderd, ongewijzigd)."""
        counts = [0, 0, 0]

        def change(entries):
            by_key = {key(e): e for e in active(entries)}
            out, stamp = [], now_ms()
            for row in rows:
                entry = from_dict(row)
                if entry is None:
                    continue
                same = by_key.get(key(entry))
                if same is not None and (same.right, same.case, same.whole) == (entry.right, entry.case, entry.whole):
                    counts[2] += 1
                    continue
                if same is not None:
                    entry.id = same.id
                    stamp = max(stamp, same.modified + 1)
                counts[0 if same is None else 1] += 1
                entry.modified, entry.by = stamp, self.who()
                by_key[key(entry)] = entry
                out.append(entry)
            return out
        with self.lock:
            self._sync(change)
        return tuple(counts)


# --- CSV, om de lijst aan iemand buiten de gedeelde map te geven ---

CSV_FIELDS = ("wrong", "right", "match_case", "whole_words")
_TRUE = {"1", "true", "ja", "yes", "waar", "x", "j", "y"}
_FALSE = {"0", "false", "nee", "no", "onwaar", "n", ""}


def to_csv(entries):
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(CSV_FIELDS)
    for e in active(entries):
        writer.writerow((e.wrong, e.right, "1" if e.case else "0", "1" if e.whole else "0"))
    return out.getvalue()


def from_csv(text):
    """Regels uit CSV-tekst: kolommen fout, goed en eventueel hoofdlettergevoelig en hele woorden. Een kopregel
    mag; komma, puntkomma (Excel in het Nederlands) of tab. Geeft (regels, overgeslagen regelnummers)."""
    text = text.lstrip("\ufeff")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows, skipped = [], []
    for n, row in enumerate(csv.reader(io.StringIO(text), dialect), 1):
        cells = [c.strip() for c in row]
        if not any(cells):
            continue
        if n == 1 and cells and cells[0].casefold() in ("wrong", "fout", "verkeerd"):
            continue
        flags = [c.casefold() for c in cells[2:4]] + ["", ""]
        if len(cells) < 2 or flags[0] not in _TRUE | _FALSE or flags[1] not in _TRUE | _FALSE:
            skipped.append(n)
            continue
        whole = True if cells[3:4] in ([], [""]) else flags[1] in _TRUE
        entry = {"wrong": cells[0], "right": cells[1], "case": flags[0] in _TRUE, "whole": whole}
        if from_dict(entry) is None:
            skipped.append(n)
            continue
        rows.append(entry)
        if len(rows) >= MAX_ENTRIES:
            break
    return rows, skipped
