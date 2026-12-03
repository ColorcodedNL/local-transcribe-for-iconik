"""De correctielijst (app/vocabulary.py): dezelfde vervangregels als zoeken en vervangen in Refine (de gedeelde
tabel tests/replace_cases.json), en de woordtiming na een vervanging.

Draaien: uv run --no-project python -B tests/test_vocabulary.py
"""
import json
import sys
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
seg = segment("Bij Univee, zei je?")
vocabulary.apply_segment(seg, [vocabulary.Entry("Univee", "Univé")])
w = seg.words[1]
check("één woord: de tijd van het oude woord, en zeker", (w.text, w.start, w.end, w.score) == ("Univé,", 1300, 1570, 1.0), w)
check("de andere woorden houden tijd en zekerheid", [(x.start, x.score) for x in seg.words[::2]] == [(1000, 0.8), (1600, 0.8)], seg.words)

seg = segment("de uni vee ploeg")
vocabulary.apply_segment(seg, [vocabulary.Entry("uni vee", "Univé")])
w = seg.words[1]
check("zin naar één woord: van het begin van het eerste tot het eind van het laatste", (w.text, w.start, w.end) == ("Univé", 1300, 1870), w)
check("en het woord erna blijft staan", (seg.words[2].text, seg.words[2].start) == ("ploeg", 1900), seg.words)

seg = segment("versie nul.zeven nu")
vocabulary.apply_segment(seg, [vocabulary.Entry("nul.zeven", "nul punt zeven")])
check("één woord naar drie: de tijd gelijk verdeeld", [(x.text, x.start, x.end) for x in seg.words[1:4]]
      == [("nul", 1300, 1390), ("punt", 1390, 1480), ("zeven", 1480, 1570)], seg.words)

# 3. Meerdere regels na elkaar, en een heel transcript.
doc = model.Transcript(language="nl", speakers=[model.Speaker("1", "Spreker 1")],
                       segments=[segment("Univee en Unick", 0), segment("eh", 5000), segment("niets", 8000)])
n = vocabulary.apply(doc, [vocabulary.Entry("Univee", "Univé"), vocabulary.Entry("Unick", "Univé"), vocabulary.Entry("eh", "")])
check("transcript: alle regels, en het lege segment is weg", n == 3 and [s.display_text() for s in doc.segments] == ["Univé en Univé", "niets"],
      [s.display_text() for s in doc.segments])
check("een lege regel doet niets", vocabulary.apply(doc, [vocabulary.Entry("  ", "x")]) == 0)

# 4. Een segment met eigen tekst (uit Iconik, zonder woorden die erbij passen): de tekst wordt vervangen.
seg = model.Segment(0, 1000, "1", [], "Welkom bij Univee")
vocabulary.apply_segment(seg, [vocabulary.Entry("Univee", "Univé")])
check("segment met alleen tekst", seg.text == "Welkom bij Univé" and not seg.words, seg.text)

print("ALLES OK" if not fails else f"{fails} FOUT")
sys.exit(1 if fails else 0)
