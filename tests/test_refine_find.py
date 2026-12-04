"""Zoeken en vervangen in Refine, in een echte browser tegen de echte ontvanger: de knop, ⌘F, ⌥⌘F en ⌘G, de
telling, hele woorden, hoofdletters, een zin over meerdere woorden, leestekens, dat typen in de balk geen sneltoets
van de speler is, Vervang en Vervang alles met de woordtiming, en ongedaan maken in één stap.

Zonder origineel, dus met alleen tekst (de speler is van WebKit, zie test_refine_window.py). Het menu Wijzig › Zoek
zit in de app (app_main.add_find_menu) en roept dezelfde functies aan; dat is hier niet te zien.

Draaien: uv run --no-project --with pynacl --with requests --with numpy --with playwright python -B tests/test_refine_find.py
"""
import json
import os
import sys
import tempfile
import threading
import types
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache") / "ms-playwright"))
TMP = Path(tempfile.mkdtemp(prefix="lt-find-"))
os.environ["HOME"] = str(TMP)
sys.path.insert(0, "app")
kr = types.ModuleType("keyring")
kr.get_password = lambda *a: None
kr.set_password = lambda *a: None
kr.delete_password = lambda *a: None
sys.modules["keyring"] = kr
for name in ("mlx", "mlx_whisper", "torch", "webview"):
    if name not in sys.modules:
        try:
            __import__(name)
        except Exception:
            sys.modules[name] = types.ModuleType(name)
import transcribe, serve, refine  # noqa: E402,E401
import transcript as model  # noqa: E402
import items  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

transcribe.print = lambda *a, **k: None
fails = 0


def check(name, cond, detail=""):
    global fails
    fails += not cond
    print(("OK   " if cond else "FOUT ") + name + (f"  [{detail}]" if detail and not cond else ""))


TEXTS = [
    (0, 1.0, "We rijden vandaag naar Kafee in Zwolle."),
    (1, 5.0, "Bij Kafee, zei je? Dat is toch de verzekeraar."),
    (0, 9.0, "Ja, het Kafeeland kantoor. Daar werkt de ka fee ploeg."),
    (1, 14.0, "Dan zie ik je straks bij kafee."),
]
pieces = []
for speaker, start, text in TEXTS:
    words, at = [], start
    for part in text.split():
        words.append({"word": " " + part, "start": at, "end": at + 0.27, "probability": 0.9})
        at += 0.3
    pieces.append((speaker, words))
doc = model.from_pieces(pieces, "nl", "Spreker", tracks=[model.Track(1, "eigen microfoon", True, -12.0)],
                        source={"connector": "iconik", "asset_id": "A1", "title": "Zoeken", "media": str(TMP / "weg" / "clip.mov")})
transcribe.save_config({"app_language": "nl"})
A1 = items.iconik("A1")
items.path(transcribe.TRANSCRIPTS_DIR, A1, ".json").parent.mkdir(parents=True, exist_ok=True)
items.path(transcribe.TRANSCRIPTS_DIR, A1, ".json").write_text(json.dumps(model.to_dict(doc)))

app = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
BASE = f"http://localhost:{app.server_address[1]}"
serve.settings.update(key="sleutel", hf_token=None, model="m", language=None, mount=None, idle_exit=False)
threading.Thread(target=app.serve_forever, daemon=True).start()
MOD = "Meta" if sys.platform == "darwin" else "Control"

errors, console = [], []
with sync_playwright() as p:
    browser = p.chromium.launch(executable_path=os.environ.get("LT_CHROMIUM") or None)
    try:
        page = browser.new_page(viewport={"width": 1280, "height": 860})
        page.on("response", lambda r: errors.append(f"{r.status} {r.url}") if r.url.startswith(BASE) and r.status >= 400 else None)
        page.on("pageerror", lambda e: console.append(str(e)))
        ev = page.evaluate
        page.goto(f"{BASE}/window/open?t={serve.SESSION}")
        page.goto(f"{BASE}/refine?item={quote(A1)}")
        page.wait_for_function("D && blocks.length === 4", timeout=15000)
        count = lambda: page.locator("#findCount").inner_text()   # noqa: E731
        hits = lambda: ev("[...document.querySelectorAll('#list .hit')].map(e => e.textContent)")   # noqa: E731

        # 1. Geen vergrootglas: het zoekveld staat altijd bovenaan, de opties nog dicht.
        check("start: geen vergrootglas meer", page.locator("#findBtn").count() == 0)
        check("start: het zoekveld staat open, met ⌘F erin", page.locator("#findIn").is_visible()
              and page.get_attribute("#findIn", "placeholder") == "Zoek in de tekst (⌘F)", page.get_attribute("#findIn", "placeholder"))
        check("start: opties, telling en knoppen nog dicht", not page.locator("#findOpts").is_visible()
              and not page.locator("#findClose").is_visible() and not page.locator("#findNext").is_visible())

        # 2. ⌘F opent de balk met de cursor erin; typen zoekt meteen.
        page.locator("#list").click(position={"x": 5, "y": 5})
        page.keyboard.press(f"{MOD}+f")
        check("⌘F: balk open, cursor in het zoekveld", page.locator("#findBar").is_visible() and ev("document.activeElement.id") == "findIn")
        check("⌘F: vervangen dicht", not page.locator("#replRow").is_visible())
        page.keyboard.type("kafee")
        check("typen klapt de opties open, met de knop Vervangen", page.locator("#findOpts").is_visible()
              and page.locator("#findMore").inner_text() == "Vervangen" and page.locator("#findClose").is_visible())
        check("zoeken: hele woorden en zonder hoofdletters, met een komma erachter", count() == "1 van 3" and hits() == ["Kafee", "Kafee,", "kafee."], f"{count()} {hits()}")
        check("zoeken: de eerste treffer is gekozen", ev("picked") == 0 and ev("finder.cur") == 0)
        check("zoeken: typen is geen sneltoets (geen splitsen, geen wijziging)", ev("edits") == 0 and ev("blocks.length") == 4)

        # 3. Volgende en vorige: Enter, ⇧Enter, ⌘G, ⇧⌘G, de knoppen; rondom.
        page.keyboard.press("Enter")
        check("Enter: naar de volgende", count() == "2 van 3" and ev("picked") == 1, count())
        page.keyboard.press(f"{MOD}+g")
        check("⌘G: naar de volgende", count() == "3 van 3" and ev("picked") == 3, count())
        page.keyboard.press(f"{MOD}+g")
        check("⌘G: na de laatste weer de eerste", count() == "1 van 3" and ev("picked") == 0, count())
        page.keyboard.press("Shift+Enter")
        check("⇧Enter: terug, rondom naar de laatste", count() == "3 van 3", count())
        page.keyboard.press(f"Shift+{MOD}+g")
        check("⇧⌘G: terug", count() == "2 van 3", count())
        page.click("#findNext")
        check("knop volgende", count() == "3 van 3", count())
        check("de huidige treffer is anders gekleurd", ev("document.querySelectorAll('#list .hit.cur').length") == 1
              and ev("document.querySelector('#list .hit.cur').textContent") == "kafee.")

        # 4. Hele woorden uit: ook midden in een langer woord.
        page.uncheck("#findWhole")
        check("hele woorden uit: Kafeeland telt mee", count().endswith("van 4") and "Kafeeland" in hits(), f"{count()} {hits()}")
        page.check("#findWhole")
        # 5. Hoofdlettergevoelig.
        page.check("#findCase")
        check("hoofdlettergevoelig: kafee met een kleine letter één keer", count() == "1 van 1" and hits() == ["kafee."], f"{count()} {hits()}")
        page.fill("#findIn", "KAFEE")
        check("hoofdlettergevoelig: niets gevonden", count() == "Niet gevonden" and ev("findPrev.disabled") and not hits(), count())
        page.uncheck("#findCase")

        # 6. Een zin over twee woorden, en tekens die in een reguliere expressie iets betekenen.
        page.fill("#findIn", "ka  fee")
        check("een zin: over twee woorden, ook met dubbele spatie getypt", count() == "1 van 1" and hits() == ["ka", "fee"], f"{count()} {hits()}")
        page.fill("#findIn", "je?")
        check("leestekens worden letterlijk gezocht", count() == "1 van 1" and hits() == ["je?"], f"{count()} {hits()}")

        # 7. Esc wist de zoekterm; de kleuren zijn weg, de opties klappen dicht, het veld blijft staan. De X doet hetzelfde.
        page.keyboard.press("Escape")
        check("Esc: zoekterm weg, geen treffers meer gekleurd, opties dicht", page.input_value("#findIn") == "" and not hits()
              and not page.locator("#findOpts").is_visible() and page.locator("#findIn").is_visible())
        page.fill("#findIn", "je?")
        page.click("#findClose")
        check("de X wist ook", page.input_value("#findIn") == "" and not hits() and not page.locator("#findOpts").is_visible())

        # 8. Een geselecteerd woord in de lijst wordt de zoekterm.
        ev("""(() => { const w = document.querySelector('#b2 .w[data-w="2"]'), r = document.createRange();
                       r.selectNodeContents(w); const s = getSelection(); s.removeAllRanges(); s.addRange(r); })()""")
        page.keyboard.press(f"{MOD}+f")
        check("⌘F met een selectie: die wordt de zoekterm", page.input_value("#findIn") == "Kafeeland" and count() == "1 van 1", f"{page.input_value('#findIn')} {count()}")

        # 9. Na een bewerking telt de balk opnieuw.
        page.fill("#findIn", "kafee")
        ev("change(() => { blocks[3].words = retime(blocks[3], 'Dan zie ik je straks.'); blocks[3].text = ''; })")
        check("na een bewerking: de telling klopt weer", count().endswith("van 2"), count())

        # 10. ⌥⌘F: vervangen erbij, met de cursor in het vervangveld omdat er al een zoekterm is.
        page.click("#findMore")
        check("de knop Vervangen klapt het vervangveld open en weer dicht", page.locator("#replRow").is_visible()
              and ev("document.activeElement.id") == "replIn")
        page.click("#findMore")
        check("en weer dicht", not page.locator("#replRow").is_visible())
        page.click("#b0 .nr")                                 # zoeken begint bij het gekozen blok
        page.keyboard.press(f"Alt+{MOD}+f")
        check("⌥⌘F: balk met vervangen open, cursor in het vervangveld",
              page.locator("#replRow").is_visible() and ev("document.activeElement.id") == "replIn" and page.get_attribute("#findMore", "aria-expanded") == "true")
        old_word = ev("JSON.stringify(blocks[0].words[4])")
        page.fill("#replIn", "Café")
        page.keyboard.press("Enter")
        w = ev("blocks[0].words[4]")
        check("Vervang (Enter): het woord vervangen, met de tijd van het oude woord en zonder golflijn",
              w["text"] == "Café" and w["start"] == json.loads(old_word)["start"] and w["end"] == json.loads(old_word)["end"] and w["score"] == 1, f"{w} {old_word}")
        check("Vervang: door naar de volgende treffer", count() == "1 van 1" and ev("picked") == 1, f"{count()} {ev('picked')}")
        check("Vervang: één wijziging, als concept bewaard", ev("edits") == 2, ev("edits"))
        page.click("#undo")
        check("ongedaan maken zet het woord terug en de treffer telt weer", ev("blocks[0].words[4].text") == "Kafee" and count().endswith("van 2"), count())

        # 11. Vervang alles: alles in één keer, één ongedaan-stap, en wat het deed staat in de balk.
        steps = ev("history.length")
        page.click("#replAll")
        check("Vervang alles: beide treffers, de komma blijft staan",
              ev("blocks[0].display") == "We rijden vandaag naar Café in Zwolle." and ev("blocks[1].display").startswith("Bij Café, zei je?"), ev("blocks.map(b => b.display)"))
        check("Vervang alles: de balk zegt hoeveel", count() == "2 vervangen" and "done" in page.get_attribute("#findCount", "class"), count())
        check("Vervang alles: één ongedaan-stap", ev("history.length") == steps + 1, ev("history.length"))
        check("Vervang alles: de vraag om het in de correctielijst te zetten", page.is_visible("#addRow")
              and page.inner_text("#addAsk").startswith("kafee → Café ook in de correctielijst?"), page.inner_text("#addAsk"))
        page.click("#addWord")
        page.wait_for_selector("#addRow.done", timeout=5000)
        check("Voeg toe: de regel staat in de correctielijst, met de opties van de balk",
              [(e.wrong, e.right, e.case, e.whole) for e in serve.words.rules()] == [("kafee", "Café", False, True)], serve.words.rules())
        check("Voeg toe: de balk zegt waar", "staat in de correctielijst" in page.inner_text("#addAsk") and not page.is_visible("#addWord"))
        page.click("#undo")
        check("ongedaan maken zet alles in één keer terug", ev("blocks[0].words[4].text") == "Kafee" and ev("blocks[1].words[1].text") == "Kafee,")

        page.click("#findIn"); page.keyboard.press("End"); page.keyboard.type("x"); page.keyboard.press("Backspace")
        check("anders zoeken: de vraag is weg", not page.is_visible("#addRow"))

        # 12. Een zin naar één woord: de tijd loopt van het eerste tot het laatste woord.
        uni, vee = ev("blocks[2].words.find(w => w.text === 'ka')"), ev("blocks[2].words.find(w => w.text === 'fee')")
        n_words = ev("blocks[2].words.length")
        page.fill("#findIn", "ka fee")
        page.fill("#replIn", "Café")
        page.click("#replAll")
        new = ev("blocks[2].words.find(w => w.text === 'Café')")
        check("zin naar één woord: van het begin van het eerste tot het eind van het laatste",
              new and new["start"] == uni["start"] and new["end"] == vee["end"] and ev("blocks[2].words.length") == n_words - 1, f"{new} {uni} {vee}")

        # 13. De vervanging past zelf op de zoekterm: Vervang blijft niet op dezelfde plek hangen.
        page.fill("#findIn", "kafee")
        page.fill("#replIn", "KAFEE")
        first = ev("finder.hits[finder.cur].i")
        page.locator("#replIn").press("Enter")
        check("vervanging die zelf weer treft: door naar de andere treffer", ev("finder.hits[finder.cur].i") != first
              and ev(f"blocks[{first}].display").count("KAFEE") == 1, f"{count()} {first}")
        page.locator("#replIn").press("Enter")
        check("en daarna is de andere ook vervangen", ev("blocks[0].words[4].text") == "KAFEE" and ev("blocks[1].words[1].text") == "KAFEE,", ev("blocks.map(b => b.display)"))

        # 14. In de concepten op deze Mac staat het resultaat.
        page.wait_for_function("saveTimer === null && saving === 0", timeout=5000)
        draft = refine.load_draft(A1)
        check("concept: de vervangingen zijn bewaard", draft is not None and "KAFEE" in json.dumps(draft), str(draft)[:200])

        # 15. De gedeelde tabel met app/vocabulary.py (tests/replace_cases.json): Refine vervangt hetzelfde.
        cases = json.loads(Path("tests/replace_cases.json").read_text(encoding="utf-8"))["cases"]
        got = ev(r"""cases => {
            const keep = blocks, out = [];
            for (const c of cases) {
              const words = c.text.split(" ").map((t, k) => ({text: t, start: 1 + k * 0.3, end: 1 + k * 0.3 + 0.27, score: 0.8}));
              const b = {start: 1, end: words[words.length - 1].end, speaker: "1", text: "", words, display: c.text};
              blocks = [b];
              $("findIn").value = c.wrong; $("findCase").checked = !!c.case; $("findWhole").checked = c.whole !== false;
              findScan();
              const n = finder.hits.length;
              if (n) replaceIn(b, finder.hits, c.right.replace(/\s+/g, " ").trim());
              out.push([b.words.map(w => w.text).join(" "), n]);
            }
            blocks = keep; $("findCase").checked = false; $("findWhole").checked = true; findScan(); paintFind();
            return out;
        }""", cases)
        for case, (text, n) in zip(cases, got):
            check(f"tabel in Refine: {case['name']}", text == case["expect"] and n == case["count"], f"{text!r} {n}")

        # 16. De correctielijst op een transcript dat er al was: eerst tellen, dan in één ongedaan-stap.
        import re as _re
        for e in serve.words.rules():
            serve.words.delete(e.id)
        page.keyboard.press("Escape")
        page.keyboard.press(f"{MOD}+f")
        page.click("#findMore") if page.is_visible("#replRow") else None
        check("de knop van de correctielijst hoort bij vervangen", not page.is_visible("#listBtn"))
        page.keyboard.press(f"Alt+{MOD}+f")
        check("met vervangen erbij: Correctielijst toepassen…", page.inner_text("#listBtn") == "Correctielijst toepassen…")
        page.click("#listBtn")
        page.wait_for_selector("#listRow:not([hidden])", timeout=5000)
        check("lijst leeg: dat staat er", "leeg" in page.inner_text("#listAsk") and not page.is_visible("#listGo"), page.inner_text("#listAsk"))
        shown = ev("blocks.map(b => b.display)")
        expect = sum(len(_re.findall(r"(?<!\w)vandaag(?!\w)", t, _re.I)) + len(_re.findall(r"(?<!\w)naar(?!\w)", t, _re.I)) for t in shown)
        serve.words.save({"wrong": "vandaag", "right": "morgen"})
        serve.words.save({"wrong": "naar", "right": "richting"})
        serve.words.save({"wrong": "komtnietvoor", "right": "x"})
        page.click("#listBtn")
        page.wait_for_selector("#listGo:visible", timeout=5000)
        check("lijst: eerst tellen, nog niets veranderd", page.inner_text("#listAsk").startswith(f"{expect} woorden te vervangen (2 regels)")
              and ev("blocks.map(b => b.display)") == shown and expect >= 2, (page.inner_text("#listAsk"), expect))
        steps = ev("history.length")
        page.click("#listGo")
        after = ev("blocks.map(b => b.display)")
        check("lijst toegepast", not any(_re.search(r"(?<!\w)(vandaag|naar)(?!\w)", t, _re.I) for t in after)
              and any("morgen" in t for t in after) and page.inner_text("#listAsk").startswith(f"{expect} vervangen"), after)
        check("lijst: één ongedaan-stap", ev("history.length") == steps + 1)
        page.click("#undo")
        check("ongedaan maken zet de lijst in één keer terug", ev("blocks.map(b => b.display)") == shown)
        page.click("#listBtn")
        page.wait_for_selector("#listGo:visible", timeout=5000)
        page.click("#listNo")
        check("annuleren: de regel is weg, niets veranderd", not page.is_visible("#listRow") and ev("blocks.map(b => b.display)") == shown)

        # 17. Rechtsklik op een woord › aan de correctielijst toevoegen: de balk opent met het woord zonder leesteken.
        page.keyboard.press("Escape")
        page.locator("#list .w", has_text="straks.").first.click(button="right")
        item = page.locator('#menu button[data-act="word"]')
        check("rechtsklik: toevoegen aan de correctielijst in het menu", item.inner_text() == "„straks” aan de correctielijst toevoegen…", item.inner_text())
        item.click()
        check("de balk opent met het woord, de cursor in het vervangveld", page.input_value("#findIn") == "straks"
              and ev("document.activeElement.id") == "replIn" and page.is_visible("#addRow") and page.is_disabled("#addWord"),
              (page.input_value("#findIn"), ev("document.activeElement.id")))
        page.keyboard.type("later")
        check("de regel volgt het vervangveld", page.inner_text("#addAsk").startswith("straks → later") and page.is_enabled("#addWord"), page.inner_text("#addAsk"))
        shown = ev("blocks.map(b => b.display)")
        page.click("#addWord")
        page.wait_for_selector("#addRow.done", timeout=5000)
        check("toegevoegd aan de lijst, het transcript zelf niet veranderd",
              ("straks", "later") in [(e.wrong, e.right) for e in serve.words.rules()] and ev("blocks.map(b => b.display)") == shown)
    finally:
        browser.close()

check("geen fouten in het venster", not console, console[:5])
check("geen mislukte verzoeken", not errors, errors[:5])
print("ALLES OK" if not fails else f"{fails} FOUT")
sys.exit(1 if fails else 0)
