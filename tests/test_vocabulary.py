"""De correctielijst (app/vocabulary.py): dezelfde vervangregels als zoeken en vervangen in Refine (de gedeelde
tabel tests/replace_cases.json), en de woordtiming na een vervanging.

Draaien: uv run --no-project python -B tests/test_vocabulary.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "app")
import transcript as model  # noqa: E402
import vocabulary  # noqa: E402

fails = 0


def check(name, cond, detail=""):
    global fails
    fails += not cond
    print(("OK   " if cond else "FOUT ") + name + (f"  [{detail}]" if detail and not cond else ""))


def segment(text, start=1000, per=300):
    words = [model.Word(t, start + k * per, start + k * per + 270, 0.8) for k, t in enumerate(text.split())]
    return model.Segment(words[0].start if words else start, words[-1].end if words else start, "1", words)


def entry(case):
    return vocabulary.Entry(case["wrong"], case["right"], case=case.get("case", False), whole=case.get("whole", True))


# 1. De gedeelde tabel: dezelfde uitkomst als Refine.
CASES = json.loads(Path("tests/replace_cases.json").read_text(encoding="utf-8"))["cases"]
for case in CASES:
    seg = segment(case["text"])
    n = vocabulary.apply_segment(seg, [entry(case)])
    check(f"tabel: {case['name']}", seg.display_text() == case["expect"] and n == case["count"], f"{seg.display_text()!r} {n}")

# 2. Woordtiming.
seg = segment("Bij Kafee, zei je?")
vocabulary.apply_segment(seg, [vocabulary.Entry("Kafee", "Café")])
w = seg.words[1]
check("één woord: de tijd van het oude woord, en zeker", (w.text, w.start, w.end, w.score) == ("Café,", 1300, 1570, 1.0), w)
check("de andere woorden houden tijd en zekerheid", [(x.start, x.score) for x in seg.words[::2]] == [(1000, 0.8), (1600, 0.8)], seg.words)

seg = segment("de ka fee ploeg")
vocabulary.apply_segment(seg, [vocabulary.Entry("ka fee", "Café")])
w = seg.words[1]
check("zin naar één woord: van het begin van het eerste tot het eind van het laatste", (w.text, w.start, w.end) == ("Café", 1300, 1870), w)
check("en het woord erna blijft staan", (seg.words[2].text, seg.words[2].start) == ("ploeg", 1900), seg.words)

seg = segment("versie nul.zeven nu")
vocabulary.apply_segment(seg, [vocabulary.Entry("nul.zeven", "nul punt zeven")])
check("één woord naar drie: de tijd gelijk verdeeld", [(x.text, x.start, x.end) for x in seg.words[1:4]]
      == [("nul", 1300, 1390), ("punt", 1390, 1480), ("zeven", 1480, 1570)], seg.words)

# 3. Meerdere regels na elkaar, en een heel transcript.
doc = model.Transcript(language="nl", speakers=[model.Speaker("1", "Spreker 1")],
                       segments=[segment("Kafee en Kaffee", 0), segment("eh", 5000), segment("niets", 8000)])
n = vocabulary.apply(doc, [vocabulary.Entry("Kafee", "Café"), vocabulary.Entry("Kaffee", "Café"), vocabulary.Entry("eh", "")])
check("transcript: alle regels, en het lege segment is weg", n == 3 and [s.display_text() for s in doc.segments] == ["Café en Café", "niets"],
      [s.display_text() for s in doc.segments])
check("een lege regel doet niets", vocabulary.apply(doc, [vocabulary.Entry("  ", "x")]) == 0)

# 4. Een segment met eigen tekst (uit Iconik, zonder woorden die erbij passen): de tekst wordt vervangen.
seg = model.Segment(0, 1000, "1", [], "Welkom bij Kafee")
vocabulary.apply_segment(seg, [vocabulary.Entry("Kafee", "Café")])
check("segment met alleen tekst", seg.text == "Welkom bij Café" and not seg.words, seg.text)

# 5. Opslag: twee Macs met elk een eigen kopie en één gedeelde map.
tmp = Path(tempfile.mkdtemp())
shared = tmp / "Nextcloud"
shared.mkdir()
folder = {"a": str(shared), "b": str(shared)}
mac_a = vocabulary.Store(tmp / "a" / "words.json", lambda: folder["a"], lambda: "Mac A")
mac_b = vocabulary.Store(tmp / "b" / "words.json", lambda: folder["b"], lambda: "Mac B")
uni = mac_a.save({"wrong": " Kafee ", "right": "Café"})
check("opslaan: spaties weg, status gedeeld", uni.wrong == "Kafee" and mac_a.status == "shared", (uni, mac_a.status))
check("het gedeelde bestand staat er", (shared / vocabulary.SHARED_NAME).is_file())
check("Mac B ziet de regel", [e.right for e in mac_b.rules()] == ["Café"], mac_b.rules())
again = mac_b.save({"wrong": "kafee", "right": "Café!"})
check("dezelfde fout-kant verandert de bestaande regel", again.id == uni.id and len(mac_a.rules()) == 1
      and mac_a.rules()[0].right == "Café!" and mac_a.rules()[0].by == "Mac B", mac_a.rules())
check("een lege fout-kant wordt geweigerd", mac_a.save({"wrong": "  ", "right": "x"}) is None)
check("te lang wordt geweigerd", mac_a.save({"wrong": "x" * 201, "right": "y"}) is None)
check("fout gelijk aan goed wordt geweigerd (verandert niets)", mac_a.save({"wrong": "Mocro  Maffia", "right": "Mocro Maffia"}) is None)
check("alleen hoofdletters anders mag wel", vocabulary.Store(tmp / "c" / "words.json").save({"wrong": "mocro", "right": "Mocro", "case": True}) is not None)

# Tegelijk: de map is even weg op Mac B, beide Macs veranderen iets.
folder["b"] = str(tmp / "weg")
mac_b.save({"wrong": "Kaffee", "right": "Café"})
check("map niet te bereiken: offline, lokaal bewaard", mac_b.status == "offline" and len(mac_b.rules()) == 2, mac_b.status)
mac_a.save({"wrong": "panenka", "right": "Panenka", "case": True})
check("Mac A weet nog niets van Kaffee", sorted(e.wrong.casefold() for e in mac_a.rules()) == ["kafee", "panenka"], mac_a.rules())
folder["b"] = str(shared)
check("terug: samengevoegd, niets kwijt", sorted(e.wrong.casefold() for e in mac_b.rules()) == ["kafee", "kaffee", "panenka"], mac_b.rules())
check("en Mac A krijgt Kaffee", sorted(e.wrong.casefold() for e in mac_a.rules()) == ["kafee", "kaffee", "panenka"], mac_a.rules())

# Verwijderen laat een grafsteen achter die de andere Mac overneemt, ook als die de regel nog had.
check("verwijderen", mac_a.delete(uni.id) and not mac_a.delete("bestaat-niet"))
check("Mac B neemt het verwijderen over", "kafee" not in [e.wrong.casefold() for e in mac_b.rules()], mac_b.rules())
stones = [e for e in mac_b.entries() if e.deleted]
check("de grafsteen blijft in het bestand", [e.id for e in stones] == [uni.id], stones)
old = vocabulary.Entry("oud", "x", id="oud", modified=vocabulary.now_ms() - 200 * 86400000, deleted=True)
check("een oude grafsteen valt weg", vocabulary.merge([old]) == [])

# De nieuwste wint, bij gelijke tijd een vaste keuze.
t = vocabulary.now_ms()
a = vocabulary.Entry("x", "a", id="1", modified=t, by="A")
b = vocabulary.Entry("x", "b", id="1", modified=t + 10, by="B")
check("de nieuwste wint, in welke volgorde ook", vocabulary.merge([a], [b])[0].right == "b" == vocabulary.merge([b], [a])[0].right)
c = vocabulary.Entry("x", "c", id="1", modified=t + 10, by="B", deleted=True)
check("gelijke tijd: de grafsteen wint", vocabulary.merge([b], [c])[0].deleted and vocabulary.merge([c], [b])[0].deleted)

# Volgorde van toepassen: de langste fout-kant eerst, op elke Mac hetzelfde.
rules = vocabulary.active([vocabulary.Entry("fee", "FEE"), vocabulary.Entry("ka fee", "Café")])
check("langste eerst", [r.wrong for r in rules] == ["ka fee", "fee"])
check("zo wordt 'ka fee' niet eerst 'ka FEE'", vocabulary.replace_text("bij ka fee", rules) == ("bij Café", 1))

# Een kapot gedeeld bestand wordt niet overschreven.
(shared / vocabulary.SHARED_NAME).write_text("{half", encoding="utf-8")
mac_a.save({"wrong": "Ikonik", "right": "Iconik"})
check("kapot gedeeld bestand: blijft staan", mac_a.status == "unreadable"
      and (shared / vocabulary.SHARED_NAME).read_text(encoding="utf-8") == "{half", mac_a.status)
check("en de regel staat wel lokaal", "Ikonik" in [e.wrong for e in mac_a.rules()])
(shared / vocabulary.SHARED_NAME).write_text(json.dumps({"format": "iets anders", "entries": []}), encoding="utf-8")
mac_a.rules()
check("een ander soort bestand ook niet", mac_a.status == "unreadable")
os.unlink(shared / vocabulary.SHARED_NAME)
mac_a.rules()
check("weg: opnieuw geschreven", mac_a.status == "shared" and (shared / vocabulary.SHARED_NAME).is_file())
check("geen tijdelijke bestanden achtergebleven", not [p for p in shared.iterdir() if p.name.startswith(".words-")])
folder["a"] = ""
mac_a.rules()
check("zonder map: alleen lokaal", mac_a.status == "local")

# 6. CSV heen en terug, en wat Excel in het Nederlands maakt.
text = vocabulary.to_csv(mac_a.entries())
check("csv met kopregel", text.startswith("wrong,right,match_case,whole_words\r\n"), text[:60])
rows, skipped = vocabulary.from_csv(text)
check("csv terug: dezelfde regels", sorted((r["wrong"], r["right"], r["case"]) for r in rows)
      == sorted((e.wrong, e.right, e.case) for e in mac_a.rules()) and not skipped, rows)
rows, skipped = vocabulary.from_csv("\ufefffout;goed\nKafee;Café\n\"a; b\";c;ja;nee\nalleen;\n;leeg\nx;y;misschien\n")
check("puntkomma, BOM, kopregel en vlaggen in het Nederlands",
      rows == [{"wrong": "Kafee", "right": "Café", "case": False, "whole": True},
               {"wrong": "a; b", "right": "c", "case": True, "whole": False},
               {"wrong": "alleen", "right": "", "case": False, "whole": True}] and skipped == [5, 6], (rows, skipped))
n = mac_b.add_many(rows)
check("importeren: drie nieuw (Kafee was verwijderd)", n == (3, 0, 0), n)
check("nog eens importeren verandert niets", mac_b.add_many(rows) == (0, 0, 3))
rows[2]["right"] = "slechts"
check("één regel anders: veranderd", mac_b.add_many(rows) == (0, 1, 2)
      and [e.right for e in mac_b.rules() if e.wrong == "alleen"] == ["slechts"])

print("ALLES OK" if not fails else f"{fails} FOUT")
sys.exit(1 if fails else 0)
