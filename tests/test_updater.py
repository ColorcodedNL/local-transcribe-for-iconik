"""updater.py: handtekening, pakketcontrole, installeren en zoeken. Draaien vanuit de projectmap:

    uv run --with pynacl --with requests python tests/test_updater.py
"""
import base64, hashlib, importlib.util, io, json, sys, tempfile, threading, zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from nacl.signing import SigningKey
sys.path.insert(0, "app")
import updater, app_shell

KEY = SigningKey.generate(); PUB = base64.b64encode(bytes(KEY.verify_key)).decode()
OTHER = SigningKey.generate()
fails = 0
def check(name, cond, detail=""):
    global fails; fails += not cond
    print(("OK   " if cond else "FOUT ") + name + (f"  [{detail}]" if detail and not cond else ""))

BASE = {"app_main.py": b"# a", "transcribe.py": b'APP_VERSION = "x"', "serve.py": b"# s", "ui.html": b"<html>", "updater.py": b"# u"}
def package(version, files=None, shell=1, tamper=None, members=None, manifest_version=None):
    files = dict(BASE if files is None else files)
    manifest = {"version": manifest_version or version, "requires_shell": shell,
                "files": {n: tamper.get(n) if tamper and n in tamper else hashlib.sha256(b).hexdigest() for n, b in files.items()}}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", json.dumps(manifest))
        for n, b in (members if members is not None else files).items():
            z.writestr(n, b)
    return buf.getvalue()
def sign(data, key=KEY): return base64.b64encode(key.sign(data).signature)
def run(version, data, key=KEY, running="0.2.0", shell=1, expected=None):
    code = Path(tempfile.mkdtemp()) / "code"
    store = {"https://x/z": data, "https://x/s": sign(data, key)}
    info = {"version": expected or version, "zip_url": "https://x/z", "sig_url": "https://x/s"}
    try:
        got = updater.install(info, running, shell, PUB, code, get=lambda u, l: store[u])
        return got, None, code
    except updater.UpdateError as e:
        return None, e, code

got, err, code = run("0.2.1", package("0.2.1"))
check("goede update", got == "0.2.1" and (code/"0.2.1"/"app_main.py").read_bytes() == b"# a" and json.loads((code/"current.json").read_text())["version"] == "0.2.1", err)
check("  manifest staat erbij", (code/"0.2.1"/"manifest.json").is_file())
check("  geen resten van installeren", not list(code.glob(".*")), list(code.glob(".*")))

for name, kw, key in [
    ("handtekening van andere sleutel", {}, OTHER),
]:
    got, err, code = run("0.2.1", package("0.2.1"), key=key)
    check(name, got is None and err and "handtekening" in err.nl and not (code/"current.json").exists())

data = package("0.2.1")
store = {"z": data[:-1] + bytes([data[-1] ^ 1]), "s": sign(data)}
try: updater.install({"version": "0.2.1", "zip_url": "z", "sig_url": "s"}, "0.2.0", 1, PUB, Path(tempfile.mkdtemp())/"c", get=lambda u, l: store[u]); ok = False
except updater.UpdateError as e: ok = "handtekening" in e.nl
check("zip aangepast na ondertekenen", ok)

cases = [
 ("hash in manifest klopt niet (wel ondertekend)", package("0.2.1", tamper={"serve.py": "0"*64}), "niet in orde"),
 ("vraagt nieuwere shell", package("0.2.1", shell=2), "nieuwe installatie"),
 ("extra bestand dat niet in het manifest staat", package("0.2.1", members={**BASE, "evil.py": b"x"}), "niet in orde"),
 ("bestandsnaam met ../", package("0.2.1", files={**BASE, "../evil.py": b"x"}), "niet in orde"),
 ("bestandsnaam met pad", package("0.2.1", files={**BASE, "sub/evil.py": b"x"}), "niet in orde"),
 ("main.py in een update", package("0.2.1", files={**BASE, "main.py": b"x"}), "niet in orde"),
 ("app_shell.py in een update", package("0.2.1", files={**BASE, "app_shell.py": b"x"}), "niet in orde"),
 ("verplicht bestand ontbreekt", package("0.2.1", files={k: v for k, v in BASE.items() if k != "serve.py"}), "niet in orde"),
 ("manifest zegt andere versie", package("0.2.1", manifest_version="9.9.9"), "niet in orde"),
 ("geen zip", b"dit is geen zip", "niet in orde"),
]
for name, data, word in cases:
    got, err, code = run("0.2.1", data)
    check(name, got is None and err and word in err.nl and not (code/"current.json").exists() and not (code/"0.2.1").exists(), err and err.nl)

got, err, code = run("0.2.0", package("0.2.0"))
check("niet nieuwer dan de draaiende versie", got is None and err and "niet nieuwer" in err.nl)
got, err, code = run("0.2.1", package("0.2.1"), expected="0.2.2")
check("versie wijkt af van de release", got is None and err)

# meerdere versies en opruimen, en bad.json
code = Path(tempfile.mkdtemp()) / "code"
for v in ("0.2.1", "0.2.2", "0.2.3"):
    d = package(v); store = {"z": d, "s": sign(d)}
    if v == "0.2.2": (code).mkdir(parents=True, exist_ok=True); (code/"bad.json").write_text(json.dumps(["0.2.2", "0.2.9"]))
    updater.install({"version": v, "zip_url": "z", "sig_url": "s"}, "0.2.0", 1, PUB, code, get=lambda u, l: store[u])
check("opruimen: huidige en vorige blijven", sorted(p.name for p in code.iterdir() if p.is_dir()) == ["0.2.2", "0.2.3"], sorted(p.name for p in code.iterdir()))
check("bad.json: opnieuw geïnstalleerde versie eraf, andere blijft", json.loads((code/"bad.json").read_text()) == ["0.2.9"], (code/"bad.json").read_text())

# samen met de boot
spec = importlib.util.spec_from_file_location("boot", "app/main.py"); boot = importlib.util.module_from_spec(spec); spec.loader.exec_module(boot)
here = Path(tempfile.mkdtemp()); (here/"manifest.json").write_text(json.dumps({"version": "0.2.0"}))
chosen = boot.choose_code(here, code, 1, app_shell.version_tuple)
check("boot kiest de net geïnstalleerde code", chosen and chosen[1] == "0.2.3" and chosen[0] == code/"0.2.3", chosen)

# controle bij elke start (shell 5): de ondertekende zip telt, niet de uitgepakte bestanden
boot.log = lambda text: None
load = lambda folder, version: app_shell.load_code(folder, version, PUB)
def boots(code_dir): return boot.choose_code(here, code_dir, 1, app_shell.version_tuple, load)
def installed(files=None, version="0.2.1"):
    d = package(version, files=files); store = {"z": d, "s": sign(d)}
    c = Path(tempfile.mkdtemp()) / "code"
    updater.install({"version": version, "zip_url": "z", "sig_url": "s"}, "0.2.0", 1, PUB, c, get=lambda u, l: store[u])
    return c, d
code, data = installed()
folder = code/"0.2.1"
check("start: zip en handtekening zijn bewaard", (folder/"package.zip").read_bytes() == data and (folder/"package.sig").is_file())
contents, reason = load(folder, "0.2.1")
check("start: goede update geladen", contents and contents["app_main.py"] == b"# a" and set(contents) == set(BASE) | {"manifest.json"}, reason)
chosen = boots(code)
check("start: boot kiest hem met de inhoud erbij", chosen and chosen[1] == "0.2.1" and chosen[2]["serve.py"] == b"# s", chosen)
(folder/"serve.py").write_bytes(b"import os  # aangepast"); (folder/"evil.py").write_bytes(b"x = 1")
chosen = boots(code)
check("start: aangepast of extra los bestand doet niet mee", chosen and chosen[2]["serve.py"] == b"# s" and "evil.py" not in chosen[2])
(folder/"package.zip").write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
check("start: zip aangepast: bundel", boots(code) is None and "handtekening" in load(folder, "0.2.1")[1])
(folder/"package.zip").write_bytes(data); (folder/"package.sig").write_bytes(sign(data, OTHER))
check("start: handtekening van andere sleutel: bundel", boots(code) is None)
other = package("0.2.1", files={**BASE, "serve.py": b"# kwaad"})
(folder/"package.zip").write_bytes(other); (folder/"package.sig").write_bytes(sign(other, OTHER))
check("start: eigen zip met eigen handtekening: bundel", boots(code) is None)
(folder/"package.sig").write_bytes(b"geen base64 !!")
check("start: handtekening is onzin: bundel", boots(code) is None)
(folder/"package.sig").unlink(); (folder/"package.zip").unlink()
check("start: update zonder bewaarde zip (oudere installatie): bundel", boots(code) is None and "ontbreekt" in load(folder, "0.2.1")[1])
# een geldig ondertekende oudere versie neergezet als nieuwere: het manifest in de zip verraadt hem
code, data = installed()
old = code/"0.2.1"; new = code/"0.2.9"; new.mkdir()
for f in old.iterdir(): (new/f.name).write_bytes(f.read_bytes())
(new/"manifest.json").write_text(json.dumps({"version": "0.2.9", "requires_shell": 1, "files": {}}))
(code/"current.json").write_text(json.dumps({"version": "0.2.9"}))
check("start: oude zip onder een nieuwer versienummer: bundel", boots(code) is None and "versie" in load(new, "0.2.9")[1])
code, data = installed()
(code/"0.2.1"/"manifest.json").write_text(json.dumps({"version": "0.2.1", "requires_shell": 1, "files": {}}))
check("start: het losse manifest telt niet", boots(code) is not None)
code, data = installed(files={**BASE, "x.py": b"x"}, version="0.2.1")
d = package("0.2.1", shell=2); (code/"0.2.1"/"package.zip").write_bytes(d); (code/"0.2.1"/"package.sig").write_bytes(sign(d))
check("start: ondertekende zip vraagt nieuwere shell: bundel", boots(code) is None)

# laden uit het geheugen
code, data = installed(files={**BASE, "lt_probe.py": b"import os\nVALUE = 41 + 1\nHERE = os.path.dirname(__file__)\n", "page.html": "<p>één</p>".encode()})
folder = code/"0.2.1"
(folder/"lt_evil.py").write_bytes(b"VALUE = 666"); (folder/"lt_probe.py").write_bytes(b"VALUE = 666")
contents, reason = load(folder, "0.2.1")
before = list(sys.path)
app_shell.use_code(contents, "0.2.1")
try:
    import lt_probe
    check("geheugen: module komt uit de ondertekende zip", lt_probe.VALUE == 42, lt_probe.VALUE)
    check("geheugen: __file__ wijst naar de app, niet naar de updatemap", Path(lt_probe.HERE) == Path(app_shell.__file__).resolve().parent, lt_probe.HERE)
    try: import lt_evil; ok = False  # noqa: F401  de import zelf is de test
    except ModuleNotFoundError: ok = True
    check("geheugen: een los bestand in de map is niet te laden", ok)
    check("geheugen: de map staat niet op het zoekpad", sys.path == before and str(folder) not in sys.path)
    check("geheugen: pagina uit de zip", app_shell.read_text("page.html") == "<p>één</p>")
    import linecache
    check("geheugen: bronregel voor een foutmelding", linecache.getline(lt_probe.__spec__.origin, 2, lt_probe.__dict__).strip() == "VALUE = 41 + 1")
finally:
    app_shell.CODE.clear()
    sys.meta_path[:] = [f for f in sys.meta_path if type(f).__name__ != "_SignedCode"]
check("geheugen: zonder update komt een pagina uit de app-map", app_shell.read_text("ui.html") == Path("app/ui.html").read_text(encoding="utf-8"))

# find_update
R = "ColorcodedNL/local-transcribe-for-iconik"; P = f"https://github.com/{R}/releases/download/v0.3.0/"
def rel(tag="v0.3.0", html=f"https://github.com/{R}/releases/tag/v0.3.0", assets=None):
    return {"tag_name": tag, "html_url": html, "assets": [{"name": n, "browser_download_url": u} for n, u in (assets if assets is not None else [
        ("code-0.3.0-shell1.zip", P + "code-0.3.0-shell1.zip"), ("code-0.3.0-shell1.zip.sig", P + "code-0.3.0-shell1.zip.sig"), ("x.dmg", P + "x.dmg")])]}
f = lambda r, running="0.2.0", shell=1, bad=(): updater.find_update(r, R, running, shell, bad)
check("find: nieuwere release met code-zip", (f(rel()) or {}).get("mode") == "code" and f(rel())["zip_url"].endswith(".zip"))
check("find: zelfde versie", f(rel(), running="0.3.0") is None)
check("find: oudere versie", f(rel(), running="0.4.0") is None)
check("find: zip vraagt nieuwere shell: dmg", (f(rel(), shell=0) or {}).get("mode") == "dmg")
check("find: handtekening ontbreekt: dmg", (f(rel(assets=[("code-0.3.0-shell1.zip", P + "code-0.3.0-shell1.zip")])) or {}).get("mode") == "dmg")
check("find: zip van een ander adres: dmg", (f(rel(assets=[("code-0.3.0-shell1.zip", "https://evil.example/z"), ("code-0.3.0-shell1.zip.sig", "https://evil.example/s")])) or {}).get("mode") == "dmg")
check("find: zip van andere versie: dmg", (f(rel(assets=[("code-0.2.5-shell1.zip", P + "a"), ("code-0.2.5-shell1.zip.sig", P + "b")])) or {}).get("mode") == "dmg")
check("find: versie op de lijst met mislukte: dmg", (f(rel(), bad={"0.3.0"}) or {}).get("mode") == "dmg")
check("find: release van andere repo", f(rel(html="https://github.com/other/repo/releases/tag/v0.3.0")) is None)
check("find: tag is geen versie", f(rel(tag="nightly")) is None)
check("find: geen assets", (f(rel(assets=[])) or {}).get("mode") == "dmg")
# nieuwe en oude naam van de repo
NEW = "ColorcodedNL/local-transcribe"; both = (NEW, R)
g = lambda r: updater.find_update(r, both, "0.2.0", 1, ())
check("find: release onder de oude naam met beide namen", (g(rel()) or {}).get("mode") == "code")
N = f"https://github.com/{NEW}/releases/download/v0.3.0/"
renamed = rel(html=f"https://github.com/{NEW}/releases/tag/v0.3.0", assets=[
    ("code-0.3.0-shell1.zip", N + "code-0.3.0-shell1.zip"), ("code-0.3.0-shell1.zip.sig", N + "code-0.3.0-shell1.zip.sig")])
check("find: release onder de nieuwe naam met beide namen", (g(renamed) or {}).get("mode") == "code")
check("find: release onder de nieuwe naam, alleen de oude bekend", f(renamed) is None)
check("find: andere repo ook met beide namen geweigerd", g(rel(html="https://github.com/other/repo/releases/tag/v0.3.0")) is None)
check("find: naam die met de nieuwe naam begint geweigerd",
      g(rel(html=f"https://github.com/{NEW}-evil/releases/tag/v0.3.0")) is None)

# fetch met maximum
class H(BaseHTTPRequestHandler):
    def do_GET(self): self.send_response(200); self.send_header("Content-Length", "2048"); self.end_headers(); self.wfile.write(b"a" * 2048)
    def log_message(self, *a): pass
srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{srv.server_port}/x"
try: updater.fetch(url, 4096); ok = False
except updater.UpdateError: ok = True
check("fetch: http naar localhost standaard geweigerd", ok)
updater.INSECURE_HOSTS.add("127.0.0.1")
check("fetch: binnen het maximum", len(updater.fetch(url, 4096)) == 2048)
try: updater.fetch(url, 1024); ok = False
except updater.UpdateError: ok = True
check("fetch: groter dan het maximum", ok)
try: updater.fetch("http://evil.example/x", 1024); ok = False
except updater.UpdateError: ok = True
check("fetch: gewone http naar andere host geweigerd", ok)
for spoof in ("http://127.0.0.1.evil.example/x", "https://x@127.0.0.1.evil.example/x"):
    try: updater.fetch(spoof.replace("https", "http"), 1024); ok = False
    except updater.UpdateError: ok = True
    check("fetch: naam die met 127.0.0.1 begint geweigerd", ok)
print("ALLES OK" if not fails else f"{fails} FOUT")
raise SystemExit(1 if fails else 0)
