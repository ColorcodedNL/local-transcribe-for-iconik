#!/usr/bin/env python3
"""Lokale ontvanger voor de Iconik Custom Action "Transcribeer".

Iconik opent in je browser http://localhost:8765/transcribe/<sleutel>?asset_ids=...
Dit programma zet die assets in een rij, transcribeert ze een voor een en
pusht het resultaat naar Iconik. De pagina in de browser toont de voortgang.

Gebruik:
    source ~/.iconik-env
    uv run serve.py
Stoppen met Ctrl+C. Luistert alleen op deze Mac zelf (127.0.0.1).
"""

import argparse
import base64
import atexit
import json
import os
import re
import subprocess
import queue
import secrets
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urljoin, urlparse

import requests

import app_shell
import connectors
import iconik
import refine
import resources
import settings as setting   # de lijst met alle instellingen; `settings` hieronder is die van een opdracht
import system
import items
import jobs as job_list
import local_files
import transcribe
import updater
import vocabulary
import worker as remote
from transcribe import Problem

PORT = 8765
PAGE_SIZE = 100
MAX_DEPTH = 5  # hoe diep collecties in collecties worden gevolgd

KEY_FILE = transcribe.CONFIG_PATH.parent / "key"
# Wie mag er bij de ontvanger? Alles behalve de paar open routes hieronder vraagt een sessie:
# - het venster van de app: een cookie met SESSION, die het bij het openen krijgt via /window/open. SESSION
#   bestaat alleen in het geheugen van deze start, dus alleen het venster van dit proces heeft hem;
# - de app zelf en een tweede start van de app (zelfde gebruiker): de sleutel uit KEY_FILE (alleen leesbaar
#   voor de eigenaar) in de header X-Local-Transcribe-Key.
# Zonder sessie kan een ander proces of een andere gebruiker op deze Mac de opdrachten, de naam van de
# ingelogde gebruiker, transcripten en beeld niet meer opvragen op poort 8765.
SESSION = secrets.token_urlsafe(32)
SESSION_COOKIE = "lt_session"


def window_url(page="/"):
    """Het adres waarmee de app haar eigen venster naar een pagina stuurt: altijd langs /window/open, zodat
    het venster de cookie zeker heeft. Start de app door een klik in Iconik, dan komt de pagina van die
    klik soms voor het eerste openen klaar is; rechtstreeks laden gaf dan 403 in het venster."""
    return f"/window/open?t={SESSION}&next={quote(page or '/', safe='')}"
KEY_HEADER = "X-Local-Transcribe-Key"
pending_login = {}        # state -> (verifier, exemplaar), voor een inlog die onderweg is
pending_back = {}         # state -> pagina waar het venster na het inloggen heen gaat (Instellingen)
pending_ids = []          # opdrachten die wachten tot er is ingelogd
window_state = {"n": 0, "page": "/"}   # wat het venster van de app moet tonen
show_hook = None  # de app zet hier een functie neer die het venster toont
save_hook = None  # idem: toont het bewaarvenster van macOS (map, naam) en geeft het gekozen pad of None
open_hook = None  # idem: laat iemand een ondertitelbestand kiezen (map) en geeft het pad of None
restart_hook = None  # idem, om opnieuw te starten na een code-update
settings_hook = None  # idem: opent het venster Instellingen, eventueel op een tab
title_hook = None  # idem: zet de titel van het venster Instellingen (pywebview neemt de <title> niet over)
clear_log_hook = None  # idem: maakt het log leeg (alleen de app weet waar het staat)


def client(instance=None):
    """De verbinding met een Iconik (zonder: de enige), of None als er nog niet is ingelogd. Via de connector
    (iconik.client), zodat de app en de connector dezelfde verbinding gebruiken."""
    return iconik.client(instance or items.iconik_source())


def iconiks():
    """De Iconik-exemplaren, op volgorde van koppelen."""
    return setting.instances("iconik")


def first_iconik():
    found = iconiks()
    return found[0] if found else None


def iconik_name(instance, own=True):
    """Hoe een Iconik in de app heet: de eigen naam uit Instellingen, anders Iconik, Iconik (2), ... op volgorde van
    koppelen (besloten 25 november; Iconik geeft zelf geen naam voor een omgeving, gemeten met tools/name_probe.py,
    nu in de git-geschiedenis)."""
    name = (setting.get("iconik.name", instance) or "").strip() if own and instance in iconiks() else ""
    if name:
        return name
    found = iconiks()
    number = found.index(instance) + 1 if instance in found else 1
    return "Iconik" if number == 1 else f"Iconik ({number})"


def iconik_rows():
    """De Iconiks voor de lijst in Instellingen: id, soort, naam, hoe verbonden, icoon."""
    rows = []
    for item in setting.integrations():
        if item["type"] != "iconik":
            continue
        account, _ = iconik_account(item["id"])
        rows.append(dict(item, name=iconik_name(item["id"]), account=account, icon=integration_icon(item["id"])))
    return rows


def premiere_icon():
    """Het icoon van de Premiere op deze Mac (uit die app zelf), of None: dan het eigen teken van het venster."""
    try:
        return system.installed_app_icon("Adobe Premiere*")
    except Exception:
        return None


def integration_rows():
    """Alle koppelingen voor de lijst in Instellingen: de Iconiks, dan Premiere (aan of uit, met een eigen icoon)."""
    rows = iconik_rows()
    for instance in premieres():
        rows.append({"id": instance, "type": "premiere", "name": "Premiere", "icon": premiere_icon(),
                     "account": "aan" if setting.get("premiere.enabled", instance) else "uit"})
    return rows


def iconik_strip(instance):
    """Wat de statusstrook van het opdrachtenvenster per Iconik toont."""
    state = remote.state_of(instance)
    return {"id": instance, "name": iconik_name(instance), "account": iconik_account(instance)[0],
            "same_as": items.same_environment(instance),
            "worker": {"enabled": worker_enabled(instance), "paused_until": state.get("paused_until"),
                       "pause_reason": state.get("pause_reason") or "", "error": state.get("error") or "",
                       "auto_on": bool(setting.get("iconik.auto_transcribe", instance)), "auto": state.get("auto")}}

# Wat de app per Iconik bijhoudt voor het venster: wie er is ingelogd en of de knoppen in Iconik staan. De eerste
# Iconik houdt de namen van vóór stap 5 (who, actions); een volgende krijgt een eigen set.
_other_iconiks = {}


def bits(instance=None):
    if instance is None or instance == first_iconik():
        return {"who": who, "actions": actions}
    return _other_iconiks.setdefault(instance, {"who": {}, "actions": {}})


def listener_key():
    """De sleutel die de app meestuurt. Wordt de eerste keer aangemaakt."""
    if os.environ.get("LISTENER_KEY"):
        return os.environ["LISTENER_KEY"]
    try:
        return KEY_FILE.read_text().strip()
    except OSError:
        key = secrets.token_hex(16)
        KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        KEY_FILE.write_text(key)
        KEY_FILE.chmod(0o600)
        return key


def enqueue(asset_ids, source=None):
    """`source`: het exemplaar van de Iconik waar de klik vandaan kwam (zonder: de enige Iconik)."""
    added = sum(add_job(asset_id, source=source) for asset_id in dict.fromkeys(asset_ids))
    waiting = [job for job in jobs if job.status == "wachtend"]
    threading.Thread(target=fill_titles, args=(waiting,), daemon=True).start()
    print(f"Ontvangen: {len(asset_ids)} asset(s), {added} toegevoegd aan de rij.")
    return added


jobs = job_list.JobList()  # de opdrachten, nieuwste achteraan (jobs.py)
jobs_lock = job_list.lock
work = queue.Queue()
settings = {}
MAX_KEPT_JOBS = job_list.MAX_KEPT
_dirty = threading.Event()


def jobs_path():
    return transcribe.CONFIG_PATH.parent / "jobs.json"


def save_jobs():
    jobs.save(jobs_path())


def touch_jobs():
    """Er is iets veranderd: de lijst wordt binnen een paar seconden bewaard (niet bij elke wijziging,
    anders schrijft een collectie van honderden assets honderd keer)."""
    _dirty.set()


def _saver():
    while True:
        _dirty.wait()
        time.sleep(2)
        _dirty.clear()
        save_jobs()


def load_jobs():
    """Haalt de bewaarde lijst terug, bij de start. Wat nog liep of wachtte is afgebroken."""
    jobs.load(jobs_path())


current = [None]          # de opdracht die nu verwerkt wordt
# Zonder opdracht en zonder open venster stopt de ontvanger zichzelf, zodat het geheugen vrijkomt.
# De volgende klik in Iconik start hem opnieuw. Het venster haalt elke paar seconden /state op.
IDLE_EXIT = int(os.environ.get("LOCALTRANSCRIBE_IDLE_EXIT", "120"))
activity = {"poll": time.time(), "done": time.time()}
# Een opdracht die zo lang niets meldt is vastgelopen, bijvoorbeeld na de slaapstand met een weggevallen
# opslag of verbinding. Monotone klok: de tijd dat de Mac sliep telt niet mee.
STALL_SECONDS = int(os.environ.get("LOCALTRANSCRIBE_STALL", "900"))
STALL_GRACE = 20          # seconden die de app krijgt om zelf af te sluiten voor we het afdwingen
last_progress = [time.monotonic()]
UI_FILE = Path(__file__).with_name("ui.html")
REFINE_FILE = Path(__file__).with_name("refine.html")
SETTINGS_FILE = Path(__file__).with_name("settings.html")
SETTINGS_TABS = ("general", "transcription", "files", "words", "integrations")


def page_text(file):
    """De tekst van een pagina van het venster. Met shell 5 of hoger via app_shell: dan komt hij bij een
    code-update uit de gecontroleerde zip in het geheugen en niet uit een map die aan te passen is."""
    reader = getattr(app_shell, "read_text", None)
    return reader(file.name) if reader else file.read_text()


def make_options(job):
    # Een opdracht uit de rij die een andere Mac heeft overgenomen, wordt niet meer naar Iconik geschreven
    # (from_queue: de connector kijkt dat na).
    return argparse.Namespace(
        item=job.item, asset_id=job.asset_id, model=settings["model"], language=settings["language"] or setting.get("transcription.language"),
        mount=settings["mount"], push=True, replace=True, speakers=None, from_queue=bool(job.remote),
        no_speakers=not transcribe.speaker_model_available(settings["hf_token"]), no_voice_check=False, out="/tmp/whisper-test")


PREFETCH_MIN_FREE_GB = setting.SCHEMA["transcription.prefetch_min_free_gb"].default   # vooruit lezen piekt rond 3,8 GB bovenop de lopende opdracht


def prefetch_room():
    """(mag vooruit lezen, reden). Vooruit lezen loopt tijdens de lopende opdracht, dus beide pieken tellen
    op (in het slechtste geval ongeveer 9,9 + 3,8 GB). Op een Mac met weinig geheugen wacht het daarom tot er
    genoeg vrij is; is dat er niet, dan leest de volgende opdracht straks zelf, zonder swappen."""
    need = setting.get("transcription.prefetch_min_free_gb")
    available, level = resources.memory()
    if level is not None and level > resources.PRESSURE_NORMAL:
        return False, "geheugendruk hoog"
    if available is not None and available < need * 1e9:
        return False, f"{available / 1e9:.1f} GB vrij, minstens {need:g} GB nodig"
    return True, ""


def start_prefetch():
    """Leest de audio van de volgende opdracht alvast in, terwijl de GPU met deze bezig is.

    Bij een netwerkvolume kost het lezen van een groot bestand tientallen seconden.
    Lukt het vooruit lezen niet (of is er een mapkeuze nodig, of te weinig geheugen vrij), dan doet de
    opdracht het later zelf.
    """
    with work.mutex:
        upcoming = next((job for job in work.queue if job.status == "wachtend"), None)
    if upcoming is None or upcoming.prefetch is not None:
        return
    room, reason = prefetch_room()
    if not room:
        print(f"Vooruit lezen overgeslagen ({reason}): {upcoming.asset_id} leest straks zelf.")
        return
    box = {"events": [], "lines": [], "result": None}

    def run():
        transcribe._local.events, transcribe._local.lines = box["events"], box["lines"]
        try:
            if client() is not None:
                def on_info(title, seconds, job=upcoming):
                    job.set(title=title or "", duration=seconds)
                box["result"] = transcribe.prepare_asset(make_options(upcoming), on_info, interactive=False)
        except transcribe.NeedsFolder:
            box["lines"].append("Vooruit lezen overgeslagen: mount point nog onbekend.")
        except Exception as error:
            box["lines"].append(f"Vooruit lezen gestopt ({type(error).__name__}: {error}), de opdracht leest zelf.")
        finally:
            transcribe._local.events = transcribe._local.lines = None

    box["thread"] = threading.Thread(target=run, daemon=True)
    upcoming.set(prefetch=box)
    box["thread"].start()
    print(f"Vooruit lezen gestart: {upcoming.asset_id}")


def listen(kind, **data):
    """Krijgt de voortgang van de motor en zet die bij de lopende opdracht."""
    last_progress[0] = time.monotonic()
    job = current[0]
    if job is None:
        return
    if kind == "stage":
        job.set(stage=data["name"], fraction=None)
        if data["name"] == "transcriberen":
            start_prefetch()  # het eigen bestand is gelezen, het netwerk is vrij
    elif kind == "progress":
        job.set(fraction=data["fraction"])
    elif kind == "language":
        job.set(language=data["code"])
    elif kind == "tracks":
        job.set(tracks=data["tracks"])


ACTION_TITLE = "Local Transcribe"
ACTION_URL = "iconiktranscribe://transcribe"
ACTION_CONTEXTS = ("ASSET", "COLLECTION", "BULK")
# De knoppen in Iconik: (titel, link, contexten). Refine transcript opent de editor, alleen op één asset.
ACTIONS = ((ACTION_TITLE, ACTION_URL, ACTION_CONTEXTS),
           ("Refine transcript", "iconiktranscribe://refine", ("ASSET",)))
actions = {}              # "state": aanwezig | ontbreekt | geweigerd | onbekend
update = {}               # nieuwere versie op GitHub: version, url, mode (code of dmg), state, error
update_lock = threading.Lock()


def version_tuple(text):
    numbers = [int(n) for n in re.findall(r"\d+", text or "")[:3]]
    return tuple(numbers + [0] * (3 - len(numbers)))


def update_view():
    """Wat het venster van een beschikbare update mag zien."""
    if not update:
        return None
    view = {key: update[key] for key in ("version", "mode", "state", "error") if key in update}
    view["waiting"] = update.get("state") == "ready" and busy()
    return view


def check_update():
    """Kijkt bij de start en daarna elke 6 uur of er op GitHub een nieuwere versie staat."""
    repos = (transcribe.RELEASES_REPO, *transcribe.OLD_RELEASES_REPOS)
    headers = {"Accept": "application/vnd.github+json",
               "User-Agent": f"{transcribe.DISPLAY_NAME}/{transcribe.APP_VERSION}"}
    while True:
        try:
            for repo in repos:  # de nieuwe naam eerst; bestaat die (nog) niet, dan de oude
                response = requests.get(f"https://api.github.com/repos/{repo}/releases/latest", headers=headers, timeout=10)
                if response.status_code != 404:
                    break
            if response.status_code == 200:
                found = updater.find_update(response.json(), repos, transcribe.APP_VERSION,
                                            app_shell.SHELL_VERSION, updater.bad_versions())
                with update_lock:
                    if update.get("state") in ("installing", "ready"):
                        pass  # er wordt al geïnstalleerd: de melding met rust laten
                    elif found:
                        if update.get("version") != found["version"]:
                            print(f"Nieuwe versie beschikbaar: {found['version']} ({found['mode']}, {found['url']})")
                        update.clear()
                        update.update(found, state="available")
                    else:
                        update.clear()
        except Exception:
            pass  # geen netwerk of GitHub onbereikbaar: volgende keer opnieuw
        time.sleep(6 * 3600)


def install_update():
    """Klik op Installeren: downloaden, controleren, neerzetten en herstarten zodra er niets meer loopt."""
    with update_lock:
        if update.get("mode") != "code" or update.get("state") not in ("available", "error"):
            return
        info = dict(update)
        update.update(state="installing", error="")

    def work():
        try:
            version = updater.install(info, transcribe.APP_VERSION)
        except updater.UpdateError as error:
            print(f"Update {info['version']} mislukt: {error.nl}")
            update.update(state="error", error=transcribe.L(error.nl, error.en))
            return
        except requests.RequestException as error:
            print(f"Update {info['version']} mislukt: {type(error).__name__}: {error}")
            update.update(state="error", error=transcribe.L("Geen verbinding met GitHub.", "No connection to GitHub."))
            return
        except Exception as error:
            print(f"Update {info['version']} mislukt: {type(error).__name__}: {error}")
            update.update(state="error", error=f"{type(error).__name__}: {error}")
            return
        update.update(state="ready")
        print(f"Code-update {version} staat klaar; de app herstart zodra er geen opdracht loopt")
        while busy():
            time.sleep(2)
        if restart_hook:
            restart_hook()

    threading.Thread(target=work, daemon=True, name="update-install").start()


ASSET_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def valid_asset_id(asset_id):
    """Een asset-ID dat de editor mag gebruiken. Het komt in een pad bij Iconik en in bestandsnamen op deze
    Mac terecht, dus alleen letters, cijfers, streepje en liggend streepje: geen schuine streep, punt of
    vraagteken waarmee het naar iets anders zou wijzen."""
    return bool(ASSET_ID_RE.fullmatch(asset_id or ""))


LOG_LIMIT = 2 * 1024 * 1024    # een grote archiefronde schrijft tientallen MB
LOG_DAYS = 7                   # bestandsnamen staan er zo hooguit twee weken in (log en .1)


def rotate_log(path, limit=LOG_LIMIT, days=LOG_DAYS, now=None, born=None):
    """Een log boven de grens, of dat langer dan `days` loopt, wordt <naam>.1 (een vorige .1 verdwijnt); daarna
    begint een leeg log. Een .1 ouder dan `days` gaat weg. Geeft True als het log zelf verplaatst is: wie het open
    heeft, moet het dan opnieuw openen. Bij het starten en elk uur (app_main.keep_log). Gemeten 26 november: 120 KB
    in 12 dagen, dus de tijd is de grens die telt, niet de grootte. `born`: wanneer dit log begon (tests);
    anders de aanmaaktijd van het bestand."""
    now = time.time() if now is None else now
    old = path.with_name(path.name + ".1")
    try:
        if now - old.stat().st_mtime > days * 86400:
            old.unlink()
    except OSError:
        pass
    try:
        info = path.stat()
        if born is None:
            born = getattr(info, "st_birthtime", info.st_mtime)
        if info.st_size == 0 or (info.st_size <= limit and now - born <= days * 86400):
            return False
        os.replace(path, old)
        return True
    except OSError:
        return False


def refine_link(url):
    """De link van de knop Refine transcript: iconiktranscribe://refine?asset_ids=<id>[,...]. Geeft de pagina
    van de editor voor het eerste asset, of None. Alleen openen: niets in de rij, dus geen sleutel nodig."""
    if not (url or "").startswith("iconiktranscribe://refine"):
        return None
    query = parse_qs(urlparse(url).query)
    ids = [i for value in query.get("asset_ids", []) for i in value.split(",") if i]
    if not ids or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", ids[0]):
        return None
    source = items.iconik_for_domain(query.get("lt_domain", [""])[0])
    return f"/refine?item={items.make(source, ids[0])}" if source else None


def action_url(url, domain):
    """De link van een knop met de omgeving erin (?lt_domain=...), zodat elke Mac weet uit welke Iconik hij komt.
    Iconik laat die query staan en zet er &asset_ids=... achter (gemeten op 20 november met tools/action_url_probe.py,
    nu in de git-geschiedenis)."""
    return f"{url}?lt_domain={domain}" if items.valid_domain(domain) else url


def missing_actions(connection, instance=None):
    """De knoppen die nog niet in deze Iconik-omgeving staan, als (context, titel, link). Een knop van vóór stap 4e
    (zonder lt_domain) telt niet: die wordt vervangen (replace_old_actions). Is het domein nog niet bekend, dan
    telt hij wel, zodat er geen tweede bij komt."""
    domain = current_domain(connection, instance)
    existing = connection.get("assets/v1/custom_actions/?per_page=200").get("objects", [])
    have = {(a.get("context"), a.get("url")) for a in existing}
    return [(context, title, action_url(url, domain)) for title, url, contexts in ACTIONS for context in contexts
            if (context, action_url(url, domain)) not in have]


def our_actions(connection, instance=None):
    """Onze knoppen in deze Iconik-omgeving: [(context, id, oud)]. Oud is een knop van vóór stap 4e (zonder lt_domain);
    nieuw is een knop met het domein van deze omgeving. Knoppen van anderen blijven buiten beeld."""
    domain = current_domain(connection, instance)
    plain = {url for _, url, _ in ACTIONS}
    own = {action_url(url, domain) for url in plain} if items.valid_domain(domain) else set()
    existing = connection.get("assets/v1/custom_actions/?per_page=200").get("objects", [])
    return [(a.get("context"), a.get("id"), a.get("url") in plain) for a in existing
            if a.get("id") and (a.get("url") in plain or a.get("url") in own)]


def replace_old_actions(connection, instance=None):
    """Vervangt de knoppen van vóór stap 4e door knoppen die zeggen uit welke omgeving ze komen (besloten 25
    november: er zijn nog geen andere gebruikers). Eerst de nieuwe plaatsen, dan de oude weghalen, zodat er nooit
    een moment zonder knop is. Alleen als het domein bekend is. Geeft het aantal vervangen knoppen."""
    if not items.valid_domain(current_domain(connection, instance)):
        return 0
    old = [(context, action_id) for context, action_id, is_old in our_actions(connection, instance) if is_old]
    if not old:
        return 0
    for context, title, url in missing_actions(connection, instance):
        connection.post(f"assets/v1/custom_actions/{context}/", {"context": context, "title": title, "type": "OPEN", "url": url})
    for context, action_id in old:
        connection.delete(f"assets/v1/custom_actions/{context}/{action_id}/")
    print(f"Knoppen in Iconik bijgewerkt: {len(old)} van een oudere versie vervangen.")
    return len(old)


def remove_actions(instance=None):
    """Haalt onze knoppen uit de Iconik-omgeving van dit exemplaar (de knop − met "ook de knoppen"). Geldt voor
    iedereen in die omgeving. Geeft het aantal."""
    connection = client(instance)
    if connection is None:
        raise Problem(transcribe.L("Niet ingelogd bij Iconik.", "Not logged in to Iconik."))
    ours = our_actions(connection, instance)
    for context, action_id, _ in ours:
        connection.delete(f"assets/v1/custom_actions/{context}/{action_id}/")
    return len(ours)


def check_actions(instance=None):
    """Kijkt of de knop al in deze Iconik-omgeving staat, en vervangt knoppen van een oudere versie. Een tweede
    koppeling naar dezelfde omgeving doet dat niet: de knoppen lopen via de eerste."""
    state = bits(instance)["actions"]
    try:
        if instance and not items.shares_queue(instance):
            state["state"] = "elders"
            return
        connection = client(instance)
        try:
            replace_old_actions(connection, instance)
        except Exception as error:   # geen rechten: dan blijft de oude knop werken en vraagt de gele balk om de nieuwe
            print(f"Knoppen in Iconik bijwerken lukte niet: {type(error).__name__}: {str(error)[:200]}")
        state["state"] = "ontbreekt" if missing_actions(connection, instance) else "aanwezig"
    except Exception:
        # niet kunnen kijken: dan vallen we de gebruiker er niet mee lastig
        state.setdefault("state", "onbekend")  # bij een storing houden we de vorige uitslag aan
    finally:
        state["checked"] = time.time()
        state["busy"] = False


def install_actions(instance=None):
    state = bits(instance)["actions"]
    try:
        connection = client(instance)
        if not replace_old_actions(connection, instance):
            for context, title, url in missing_actions(connection, instance):
                connection.post(f"assets/v1/custom_actions/{context}/",
                                {"context": context, "title": title, "type": "OPEN", "url": url})
        state["state"] = "aanwezig"
        print("De knoppen van Local Transcribe staan in Iconik.")
    except Exception as error:
        state["state"] = "geweigerd"
        print(f"Knop in Iconik zetten lukte niet: {error}")


who = {}                  # "name": wie er is ingelogd, zodra dat is opgehaald


def fetch_who(instance=None):
    found = bits(instance)["who"]
    try:
        user = client(instance).get("users/v1/users/current/")
        remember_domain(user, instance)
        full = " ".join(part for part in (user.get("first_name"), user.get("last_name")) if part)
        email = user.get("email") or ""
        found["name"] = f"{full} ({email})" if full and email else full or email
    except Exception:
        found["name"] = ""  # dan tonen we alleen dat er verbinding is


def remember_domain(user, instance=None):
    """Onthoudt bij welke Iconik-omgeving (system_domain_id) het exemplaar hoort, voor de knoppen (items.py)."""
    domain = (user or {}).get("system_domain_id")
    source = instance or items.iconik_source()
    if source and items.valid_domain(domain) and setting.noted(source, items.DOMAIN_KEY) != domain:
        setting.note(source, items.DOMAIN_KEY, domain)
        remote.wake.set()   # een andere koppeling naar dezelfde omgeving doet nu niet meer mee aan de rij


def current_domain(connection, instance=None):
    """Het system_domain_id van de verbonden omgeving: wat dit exemplaar weet, anders bij Iconik opgehaald."""
    source = instance or items.iconik_source()
    domain = setting.noted(source, items.DOMAIN_KEY) if source else None
    if not domain:
        remember_domain(connection.get("users/v1/users/current/"), source)
        domain = setting.noted(source, items.DOMAIN_KEY) if source else None
    return domain or ""


storage_names = {}        # storage-ID -> naam in Iconik, voor de instellingen


def fetch_storage_name(storage_id, instance=None):
    try:
        storage_names[storage_id] = client(instance).get(f"files/v1/storages/{storage_id}/").get("name") or ""
    except Exception:
        storage_names[storage_id] = ""  # geen recht of geen verbinding: dan zonder naam


def mount_list(mounts, instance=None):
    rows = []
    for storage_id, path in mounts.items():
        if storage_id not in storage_names:
            storage_names[storage_id] = ""
            threading.Thread(target=fetch_storage_name, args=(storage_id, instance), daemon=True).start()
        rows.append({"id": storage_id, "name": storage_names[storage_id], "path": path})
    return rows


def change_mount(storage_id, remove=False, instance=None):
    mounts = setting.get("iconik.mounts", instance)
    if storage_id not in mounts:
        return
    seen.update(offline=None, looked=[])     # opnieuw kijken voor de statusstrook
    storage_wake.set()
    if remove:
        transcribe.set_mount(storage_id, None, instance)
        return
    name = storage_names.get(storage_id) or storage_id
    folder = transcribe.ask_folder(transcribe.L(
        f"ISG \u201c{name}\u201d: kies het mount point van deze ISG op deze Mac.",
        f"ISG \u201c{name}\u201d: choose the mount point of this ISG on this Mac."), mounts[storage_id])
    if folder:
        transcribe.set_mount(storage_id, folder, instance)   # na het venster opnieuw gelezen, zie set_mount
        storage_wake.set()


def iconik_account(instance=None):
    """Hoe deze Mac met een Iconik verbonden is: ("geen" | "uitgelogd" | "gebruiker" | "token", client-ID). Start op
    de achtergrond de controle op de knoppen in Iconik en het ophalen van de naam van de gebruiker."""
    instance = instance or first_iconik()
    actions, who = bits(instance)["actions"], bits(instance)["who"]
    client_id = setting.get("iconik.client_id", instance) if instance else ""
    connection = client(instance) if instance else client()
    account = ("geen" if connection is None and not client_id else
               "uitgelogd" if connection is None else
               "gebruiker" if connection.uses_login else "token")
    if connection is None:
        actions.clear()
    elif "state" not in actions or (not actions.get("busy") and actions.get("state") != "geweigerd" and time.time() - actions.get("checked", 0) > 60):
        actions.setdefault("state", "onbekend")
        actions["busy"] = True
        threading.Thread(target=check_actions, args=(instance,), daemon=True).start()
    if connection is not None and "name" not in who:
        who["name"] = ""
        threading.Thread(target=fetch_who, args=(instance,), daemon=True).start()
    return account, client_id


def app_state():
    """Alles wat het venster toont, als gegevens."""
    now = datetime.now()
    out = []
    several = len(iconiks()) > 1
    for row in jobs.views():
        end = row["finished"] or now
        out.append({
            "n": row["n"], "item": row["item"], "asset_id": row["asset_id"], "title": row["title"],
            "status": row["status"], "message": row["message"],
            "added": row["added"].strftime("%H:%M"), "stage": row["stage"],
            "fraction": row["fraction"], "tracks": row["tracks"],
            "duration": row["duration"],
            "result": row["result"], "language": row["language"],
            "refine": refine.marks(row["item"]) if row["status"] == "klaar" and row["item"] else None,
            "elapsed": (end - row["started"]).total_seconds() if row["started"] else None,
            "auto": row["auto"],
            "source": iconik_name(items.source(row["item"])) if several and items.is_iconik(row["item"]) else "",
            "local": row["item"].startswith("local:"), "group": row["group"], "where": where(row),
            "gone": bool(row["path"]) and row["path"] in gone_paths and row["status"] not in ("wachtend", "bezig"),
        })
    first = first_iconik()
    account, _ = iconik_account(first)
    following = watched()
    groups = {row["group"] for row in out if row["group"]} | set(following)
    seen_now = watch_state.get("settling_by_folder") or {}
    folders = [{"path": path, "name": Path(path).name or path, "watched": path in following,
                "paused": path in following and following[path]["paused"],
                "new": seen_now.get(path, []) if path in following else []} for path in sorted(groups)]
    # Alleen wat het opdrachtenvenster gebruikt; het venster Instellingen haalt zijn gegevens bij /settings-data.
    # De statusstrook toont (nog) de eerste Iconik; per Iconik komt met het venster van stap 5e-2.
    return {
        "jobs": out, "folders": folders, "place": setting.get("files.transcript_place"),
        "watch": {"count": len(following), "paused": sum(opts["paused"] for opts in following.values()),
                  "waiting": watch_state["waiting"], "settling": watch_state["settling"],
                  "settling_names": watch_state["settling_names"],
                  "ready": watch_state["ready"],
                  "reason": watch_state["reason"], "values": watch_state["values"],
                  "offline": [Path(p).name for p in watch_state["offline"]]},
        "account": account, "actions": bits(first)["actions"].get("state", "onbekend"), "lang": transcribe.app_language(),
        "iconiks": [iconik_strip(instance) for instance in iconiks()],
        "update": update_view(), "mounts": mount_list(setting.get("iconik.mounts", first), first), "storage": storage_view(),
        "worker": dict(remote.state_of(first), enabled=worker_enabled(first), machine=remote.machine_name(first),
                       machine_alias=remote.alias_of(first), computer=remote.computer_name(),
                       login=login_item_on(), login_available=bundle_path() is not None,
                       iconik_language=worker_languages(first)[1], auto_on=setting.get("iconik.auto_transcribe", first),
                       auto_audio=setting.get("iconik.auto_audio", first), awake=awake["on"]),
    }


def where(row):
    """De tweede regel van een lokale opdracht: de submap binnen zijn groep, of de map waar het bestand in staat.
    Alleen namen, nooit het hele pad."""
    if not row.get("path"):
        return ""
    parent = Path(row["path"]).parent
    if row.get("group"):
        try:
            inside = parent.relative_to(row["group"])
            return "" if str(inside) == "." else str(inside)
        except ValueError:
            pass
    return parent.name


def clear_finished():
    jobs.clear_finished()
    save_jobs()


wipe_offers = {}      # kenmerk -> (paden, tijd): wat Toch wissen mag wissen (stap 6f)
wipe_lock = threading.Lock()
WIPE_SECONDS = 600


def wipe_beside(token):
    """Toch wissen: de bestanden van één eerdere vraag, één keer, binnen tien minuten. Het venster stuurt alleen het
    kenmerk, nooit een pad."""
    with wipe_lock:
        offer = wipe_offers.pop(token or "", None)
    if offer is None or time.time() - offer[1] > WIPE_SECONDS:
        return {"ok": False, "error": transcribe.L("Dat kan niet meer: kies opnieuw Verwijder ook van deze Mac.",
                                                   "That is no longer possible: choose Also remove from this Mac again.")}
    result = local_files.wipe(offer[0])
    print(f"[{datetime.now():%H:%M:%S}] naast de media definitief gewist: {len(result['wiped'])}"
          + "".join(f", {name} blijft staan ({why})" for name, why in result["kept"]))
    return {"ok": True, **result}


def remove_jobs(number, everything=False, sidecars=False):
    """Eén regel uit de lijst halen (✕, ⌫ of rechtsklik). Met everything ook de andere afgeronde regels van
    hetzelfde item en alles wat de app daarvan op deze Mac bewaart (refine.forget_item). Met sidecars (stap 6f, een
    lokaal bestand) ook het transcript en de ondertitels naast de media, naar de prullenmand
    (local_files.remove_written). Een opdracht die wacht of loopt blijft staan.
    Geeft {"ok", "removed": aantal regels, "files": wat er van de Mac weg is, "trashed", "kept"}."""
    gone, item, error = jobs.remove(number, everything)
    if error:
        return {"ok": False, "error": error}
    save_jobs()
    beside = {"trashed": [], "kept": []}
    if everything and sidecars and item and items.source(item) == local_files.NAME:
        beside = local_files.remove_written(items.key(item), refine.subtitle_paths(item))
        paths = beside.pop("wipe")
        if paths:   # geen prullenmand: het venster biedt Toch wissen, met dit kenmerk in plaats van de paden
            token = secrets.token_hex(12)
            with wipe_lock:
                for old in [t for t, (_, at) in wipe_offers.items() if time.time() - at > WIPE_SECONDS]:
                    wipe_offers.pop(old)
                wipe_offers[token] = (paths, time.time())
            beside["wipe"] = {"token": token, "names": [Path(p).name for p in paths]}
        if beside["trashed"] or beside["kept"]:
            print(f"[{datetime.now():%H:%M:%S}] naast de media: {len(beside['trashed'])} naar de prullenmand"
                  + "".join(f", {name} blijft staan ({why})" for name, why in beside["kept"]))
    files = refine.forget_item(item) if everything and item else []
    if files:
        print(f"[{datetime.now():%H:%M:%S}] van deze Mac verwijderd: {len(files)} bestand(en) van één item")
    return {"ok": True, "removed": len(gone), "files": files, **beside}


def add_failed(title, message):
    """Een rode regel in de lijst zonder opdracht erachter, bijvoorbeeld voor een collectie die niet
    uit te pakken was. Zo ziet de gebruiker het ook als de klik in Iconik allang is afgehandeld."""
    jobs.add_failed(title, message)
    touch_jobs()


def add_job(asset_id, remote=0, auto=False, source=None):
    """`remote`: de opdracht komt uit de rij in Iconik (werker-modus), het resultaat gaat daar terug.
    Het is het nummer van de poging (1, 2 of 3); 0 betekent een gewone opdracht.
    `auto`: automatisch opgepakt door auto transcribe, niet aangevraagd (alleen voor de weergave).
    `source`: het exemplaar van de Iconik; zonder de enige Iconik."""
    item = items.iconik(asset_id, source)
    if item is None:
        return False
    job = jobs.add(item, remote=remote, auto=auto)
    if job is None:
        return False
    touch_jobs()
    work.put(job)
    if remote:   # opdrachten uit de rij in Iconik hebben nog geen titel: ophalen, anders staat er een asset-ID
        threading.Thread(target=fill_titles, args=([job],), daemon=True).start()
    return True


PLACE = "plek"   # status: kan hier niet schrijven, wacht tot iemand een andere plek kiest (stap 6d)
PAUSED = job_list.PAUSED   # status: de gevolgde map van deze groep is gepauzeerd, start pas na Hervat


def waiting_for_place(path):
    """Staat er voor dit bestand al een opdracht die op een plek wacht?"""
    with jobs_lock:
        return any(job.path == str(path) and job.status == PLACE for job in jobs)


def held_by_pause(path):
    with jobs_lock:
        return any(job.path == str(path) and job.status == PAUSED for job in jobs)


def add_local(paths, auto=False, group=""):
    """Lokale bestanden in de rij (slepen, Kies bestanden…, een gevolgde map). Een map wordt eenmalig uitgepakt: alle
    video en audio erin en in de submappen (audio alleen met files.audio), als groep met die map. Leest van elk
    bestand de vingerafdruk; op een netwerkvolume kost dat zo'n 60 ms per bestand, dus de routes laten dit in een
    eigen draad lopen. Een bestand dat al wacht of loopt (ook een kopie met dezelfde vingerafdruk) komt er niet twee
    keer in: de kopie krijgt het transcript als die opdracht klaar is. Geeft {"added", "skipped"}."""
    added = skipped = 0
    found, writable = [], {}   # writable: per map de uitkomst van de schrijftest, één keer per map
    for text in dict.fromkeys(str(p) for p in paths):
        path = Path(text)
        try:
            if path.is_absolute() and path.is_dir():
                found += [(media, str(path)) for media in local_files.media_in(path, True, setting.get("files.audio"))]
                continue
        except OSError:
            pass
        found.append((path, group))
    for path, in_group in found:
        try:
            if not (path.is_absolute() and path.is_file() and local_files.is_media(path)):
                skipped += 1
                continue
            item, title = local_files.remember(path)
        except OSError as error:
            print(f"Bestand niet toegevoegd ({type(error).__name__}).")
            skipped += 1
            continue
        if waiting_for_place(path) or held_by_pause(path):
            continue   # wacht al op een plek, of staat gepauzeerd in de lijst
        try:
            folder = local_files.directory_for(path)
        except Problem:
            folder = None   # In één map zonder map: de opdracht zegt het zelf
        if folder is not None and str(folder) not in writable:
            writable[str(folder)] = local_files.can_write(folder)
        problem = writable.get(str(folder)) if folder is not None else None
        job = jobs.add(item, auto=auto, title=title, group=in_group, path=str(path))
        if job is None:
            continue   # wacht of loopt al; de kopie staat in local-files.json en komt mee
        added += 1
        touch_jobs()
        if problem:
            # Vooraf gezien: hier kan niet geschreven worden. Niets transcriberen tot iemand een plek kiest.
            job.set(status=PLACE, message=transcribe.L(f"Kan hier niet schrijven: {local_files.reason_text(problem)}.",
                                                       f"Cannot write here: {local_files.reason_text(problem)}."))
            continue
        if in_group and in_group in paused_folders():
            job.set(status=PAUSED)   # een gepauzeerde map opnieuw gesleept: erbij, maar niet starten
            continue
        work.put(job)
    if added or skipped:
        print(f"Lokale bestanden: {added} toegevoegd" + (f", {skipped} overgeslagen (geen media of niet te lezen)." if skipped else "."))
    return {"added": added, "skipped": skipped}


# --- gevolgde mappen (watch folders) ---
#
# Een map die de app in de gaten houdt: nieuwe video en audio erin komt vanzelf in de rij, als groep met die map,
# één tegelijk en alleen als deze Mac ruimte heeft (dezelfde meting als automatisch transcriberen in Iconik). Een
# bestand telt pas als het 15 seconden niet meer veranderd is (nog aan het kopiëren). Wat al een transcript naast zich
# heeft, of eerder mislukte en sindsdien niet veranderde (local_files.skip), slaat hij over. Houdt de Mac niet
# wakker: dat doet alleen een opdracht die loopt.

WATCH_EVERY = 10          # seconden tussen twee rondes; na elke klare opdracht ook meteen een ronde
WATCH_SETTLE = 15         # zo lang moet een bestand onveranderd zijn. Kort: een kopie die toch nog liep, mislukt op een
                          # half bestand en komt terug zodra het bestand verandert (local_files.skip geldt dan niet meer)
WATCH_DONE_RECHECK = 10   # een bestand met transcript pas na zoveel rondes opnieuw bekijken
watch_wake = threading.Event()
watch_seen = {}           # pad -> (grootte, mtime, eerst gezien)
watch_done = {}           # pad -> ronde waarin het een transcript had
watch_state = {"round": 0, "waiting": 0, "settling": 0, "settling_names": [], "settling_by_folder": {}, "ready": None, "reason": "", "values": {}, "offline": []}


def watched():
    """De gevolgde mappen: {pad: {"subfolders": bool, "paused": bool}}, alleen wat bruikbaar is."""
    found = setting.get("files.watched")
    return {path: {"subfolders": bool((opts or {}).get("subfolders", True)), "paused": bool((opts or {}).get("paused"))}
            for path, opts in found.items() if isinstance(path, str) and Path(path).is_absolute()}


def paused_folders():
    return {path for path, opts in watched().items() if opts["paused"]}


def set_watch(path, on=True, subfolders=None):
    """Volgt een map (of niet meer). Wat er al in de lijst staat, blijft staan. Geeft {"ok"} of {"ok": False, "error"}."""
    path = str(path or "").rstrip("/")
    if not path or not Path(path).is_absolute() or len(Path(path).parts) < 2:
        return {"ok": False, "error": "path"}   # leeg, relatief, of de hele schijf (/)
    if on and not Path(path).is_dir():
        return {"ok": False, "error": transcribe.L("Deze map is er niet (meer).", "This folder does not exist (any more).")}

    def change(current):
        if on:
            old = current.get(path) if isinstance(current.get(path), dict) else {}
            keep = old.get("subfolders", True) if subfolders is None else bool(subfolders)
            current[path] = {"subfolders": keep, **({"paused": True} if old.get("paused") else {})}
        else:
            current.pop(path, None)
    setting.update("files.watched", change)
    print(f"[{datetime.now():%H:%M:%S}] map " + ("gevolgd" if on else "niet meer gevolgd"))
    watch_wake.set()
    return {"ok": True}


def pause_watch(path, on=True):
    """Pauze bij een gevolgde map: de app kijkt niet meer in de map en de wachtende opdrachten van die groep starten
    niet (status gepauzeerd); wat al loopt, loopt af. De pauze blijft na een herstart staan tot Hervat. Hervat kan ook
    bij een groep die niet meer gevolgd wordt maar nog gepauzeerde regels heeft. Geeft {"ok"} of {"ok": False}."""
    path = str(path or "").rstrip("/")
    following = path in watched()
    if not path or (on and not following):
        return {"ok": False, "error": "path"}
    if following:
        def change(current):
            old = current.get(path) if isinstance(current.get(path), dict) else {}
            current[path] = {**old, "paused": True} if on else {k: v for k, v in old.items() if k != "paused"}
        setting.update("files.watched", change)
    with jobs_lock:
        held = [job for job in jobs if job.group == path and job.status == ("wachtend" if on else PAUSED)]
        for job in held:
            job.set(status=PAUSED if on else "wachtend")
    if not on:
        for job in held:
            work.put(job)
    touch_jobs()
    save_jobs()
    print(f"[{datetime.now():%H:%M:%S}] map " + ("gepauzeerd" if on else "hervat") + f", {len(held)} opdracht(en)")
    watch_wake.set()
    return {"ok": True}


def watch_view():
    """De gevolgde mappen voor het venster: naam, pad, submappen en of hij nu bereikbaar is."""
    offline = set(watch_state.get("offline") or [])
    return [{"path": path, "name": Path(path).name or path, "subfolders": opts["subfolders"], "offline": path in offline,
             "paused": opts["paused"]}
            for path, opts in sorted(watched().items(), key=lambda kv: Path(kv[0]).name.lower())]


def _active_paths():
    """Bestanden waar een opdracht voor wacht, loopt of op een plek wacht: een gevolgde map voegt ze niet opnieuw toe."""
    with jobs_lock:
        return {job.path for job in jobs if job.path and (job.active or job.status in (PLACE, PAUSED))}


def watch_round(now=time.time):
    """Eén ronde langs de gevolgde mappen. Geeft het pad dat in de rij ging, of None."""
    watch_state["round"] += 1
    folders = watched()
    candidates, offline, active, settling, names, by_folder = [], [], _active_paths(), 0, [], {}
    audio = setting.get("files.audio")
    for folder, opts in folders.items():
        if opts["paused"]:
            continue   # gepauzeerd: niet kijken, ook niet of hij bereikbaar is
        if not timed(system.mount_reachable, folder, default=False):
            offline.append(folder)
            continue
        for media in local_files.media_in(folder, opts["subfolders"], audio):
            text = str(media)
            if text in active or watch_state["round"] - watch_done.get(text, -WATCH_DONE_RECHECK) < WATCH_DONE_RECHECK:
                continue
            if local_files.has_transcript(media):
                watch_done[text] = watch_state["round"]
                continue
            watch_done.pop(text, None)
            try:
                st = media.stat()
            except OSError:
                continue
            if local_files.skipped(media):
                continue
            seen = watch_seen.get(text)
            if seen is None or seen[:2] != (st.st_size, st.st_mtime):
                watch_seen[text] = (st.st_size, st.st_mtime, now())
                settling += 1   # net gezien: de strook en de groep zeggen het meteen, opgepakt pas als het stilstaat
                names.append(media.name)
                by_folder.setdefault(folder, []).append(media.name)
                continue
            if now() - seen[2] < WATCH_SETTLE or now() - st.st_mtime < WATCH_SETTLE:
                settling += 1
                names.append(media.name)
                by_folder.setdefault(folder, []).append(media.name)
                continue
            candidates.append((st.st_mtime, text, folder))
    watch_state.update(waiting=len(candidates), settling=settling, settling_names=names[:3],
                       settling_by_folder={k: v[:20] for k, v in by_folder.items()}, offline=offline)
    if not candidates:
        watch_state.update(ready=None, reason="", values={})
        return None
    if busy() or quit_after.is_set() or quit_asking.is_set():
        watch_state.update(ready=False, reason="busy", values={})
        return None
    meter.start()
    ready, reason, values = meter.check({key: setting.get(f"transcription.{key}") for key in resources.DEFAULTS})
    watch_state.update(ready=ready, reason="" if ready else reason,
                       values={k: round(v, 1) if isinstance(v, float) else v for k, v in values.items()})
    if not ready:
        return None
    _, text, folder = max(candidates)   # nieuwste eerst, zoals automatisch transcriberen
    add_local([text], auto=True, group=folder)
    return text


def timed(function, *args, default=None, seconds=10):
    """Roept function aan met een tijdslimiet: een netwerkkoppeling die niet reageert, mag de ronde niet ophouden."""
    box = []
    worker_thread = threading.Thread(target=lambda: box.append(function(*args)), daemon=True)
    worker_thread.start()
    worker_thread.join(seconds)
    return box[0] if box else default


gone_paths = set()   # lokale opdrachten waarvan het bestand niet meer op zijn plek staat (check_gone)


def _volume_there(path):
    """Is het volume van dit pad er? Een opslag die even weg is, maakt een bestand niet "weggehaald"."""
    parts = Path(path).parts
    return not (len(parts) > 2 and parts[1] == "Volumes") or os.path.ismount(os.path.join("/", parts[1], parts[2]))


def check_gone():
    """Welke afgeronde lokale opdrachten hun bestand kwijt zijn: iemand haalde het weg of verplaatste het (een gevolgde
    map als inbox: erin, laten transcriberen, eruit). Het venster toont die grijs, onderaan hun groep."""
    with jobs_lock:
        paths = {job.path for job in jobs if job.path and not job.active}
    found = set()
    for path in paths:
        try:
            if _volume_there(path) and not os.path.exists(path):
                found.add(path)
        except OSError:
            continue
    gone_paths.clear()
    gone_paths.update(found)
    return found


def watch_folders():
    """Draait altijd; doet alleen iets als er gevolgde mappen zijn. Met een gevolgde map meet de app alvast hoe druk de
    Mac is (de meter heeft een minuut nodig voor een oordeel), zodat een nieuw bestand daar niet op hoeft te wachten."""
    while True:
        try:
            if watched():
                meter.start()
                watch_round()
            timed(check_gone, default=None)
        except Exception as error:
            print(f"Mappen volgen: {type(error).__name__}: {error}")
        watch_wake.wait(WATCH_EVERY)
        watch_wake.clear()


def fill_titles(new_jobs):
    """Haalt op de achtergrond de titels op, zodat de rij leesbaar is."""
    for job in new_jobs:
        if job.title:
            continue
        try:
            title = client(items.source(job.item)).get(f"assets/v1/assets/{job.asset_id}/").get("title")
            with jobs_lock:
                if title and not job.title:
                    job.title = title
        except Exception:
            pass  # de titel is alleen voor de weergave


def collection_assets(iconik, collection_id, depth=0):
    """Alle asset-ID's in een collectie, inclusief onderliggende collecties."""
    found, page = [], 1
    while True:
        objects = iconik.get(
            f"assets/v1/collections/{collection_id}/contents/?per_page={PAGE_SIZE}&page={page}"
        ).get("objects", [])
        for item in objects:
            kind = item.get("object_type") or item.get("type")
            if kind == "assets":
                found.append(item["id"])
            elif kind == "collections" and depth < MAX_DEPTH:
                found += collection_assets(iconik, item["id"], depth + 1)
        if len(objects) < PAGE_SIZE:
            return found
        page += 1


def queue_request(requests_waiting):
    """Zet opdrachten in de rij; `requests_waiting` is een lijst (asset_ids, collection_ids[, domein]). Het domein
    is het system_domain_id uit de knop (?lt_domain=...); zonder komt de knop van vóór stap 4e: de enige Iconik.
    Een knop uit een andere omgeving dan waarmee deze Mac verbonden is, wordt een rode regel.
    Losse assets meteen. Collecties worden in een eigen draad uitgepakt: een grote collectie kost
    vele pagina's bij Iconik, en binnen het verzoek liep dat tegen de 60 seconden van de klik aan."""
    by_source = {}
    for request in requests_waiting:
        assets, collections, domain = (tuple(request) + ("",))[:3]
        source = items.iconik_for_domain(domain)
        if source is None:
            print("Knop uit een andere Iconik-omgeving dan waarmee deze Mac verbonden is: niets in de rij.")
            add_failed(transcribe.L("Knop uit een andere Iconik-omgeving", "Button from another Iconik environment"),
                       transcribe.L("Deze Mac is met een andere Iconik-omgeving verbonden dan die van de knop. Niets in de rij gezet.",
                                    "This Mac is connected to another Iconik environment than the button's. Nothing was queued."))
            continue
        assets_and_collections = by_source.setdefault(source, ([], []))
        assets_and_collections[0].extend(assets)
        assets_and_collections[1].extend(collections)
    for source, (asset_ids, collection_ids) in by_source.items():
        if asset_ids:
            enqueue(asset_ids, source)
        if collection_ids:
            threading.Thread(target=unpack_collections, args=(collection_ids, source), daemon=True, name="collecties").start()


def unpack_collections(collection_ids, source=None):
    """Pakt collecties uit en zet de assets in de rij. Lukt dat niet, dan een rode regel in de lijst."""
    for collection_id in collection_ids:
        try:
            connection = client(source)
            if connection is None:
                raise Problem(transcribe.L("Niet ingelogd bij Iconik.", "Not logged in to Iconik."))
            found = collection_assets(connection, collection_id)
        except Exception as error:
            name = collection_id
            try:
                name = client(source).get(f"assets/v1/collections/{collection_id}/").get("title") or collection_id
            except Exception:
                pass
            print(f"Collectie {collection_id} uitpakken mislukte: {error}")
            add_failed(transcribe.L(f"Collectie {name}", f"Collection {name}"),
                       transcribe.L(f"Uitpakken mislukte: {error}", f"Could not unpack: {error}")[:300])
            continue
        if found:
            enqueue(found, source)
        else:
            print(f"Collectie {collection_id} bevat geen assets.")


def split_ids(values):
    return [part.strip() for value in values for part in value.split(",") if part.strip()]


def clock(seconds):
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def running(job):
    """Tekst voor een opdracht die bezig is: hoe lang al, en hoe lang de audio is."""
    if job.status != "bezig" or not job.started:
        return ""
    text = f"{clock((datetime.now() - job.started).total_seconds())} bezig"
    if job.duration:
        text += f", audio duurt {clock(job.duration)}"
    return text


def status_page(note=""):
    """Het venster: een vaste pagina die zelf de gegevens ophaalt bij /state."""
    return page_text(UI_FILE).replace('"__NOTE__"', json.dumps(note))


def settings_page():
    """Het venster Instellingen, in de taal van de app."""
    return page_text(SETTINGS_FILE).replace('"__LANG__"', json.dumps(transcribe.app_language()))


# Routes die iets veranderen: alleen als POST met de header X-Local-Transcribe, die alleen het venster
# meestuurt (en de sessie, zoals alles). Een link, een plaatje of een formulier op een andere pagina kan zo'n
# verzoek niet maken. De waarden staan nog in de querystring, zoals voorheen.
def set_labels_language(code, instance=None):
    """De labels van de rij in Iconik in deze taal. Gelden voor iedereen in die Iconik-omgeving; daarom eerst
    in Iconik en pas daarna bewaren. Een fout gaat als Problem of andere fout naar boven."""
    iconik.set_labels_language(instance or items.iconik_source(), code)


def _after_host(old, new, instance=None):
    if old != new:   # een andere Iconik-omgeving: de inlog en het domein horen bij de oude
        source = instance or items.iconik_source()
        transcribe.clear_login(source)
        bits(source)["who"].clear()
        bits(source)["actions"].clear()
        if source:
            setting.note(source, items.DOMAIN_KEY, None)
        integration_icon(source)   # het icoon van de nieuwe omgeving alvast zoeken


def _wake_worker(old, new, instance=None):
    remote.resume(instance)
    remote.wake.set()


def _wake_auto(old, new, instance=None):
    storage_wake.set()  # meteen kijken of de opslag er is
    remote.wake.set()   # meteen kijken, en de meter begint te meten


# Wat er na het bewaren moet gebeuren: functie(oude waarde, nieuwe waarde, exemplaar).
AFTER_SAVE = {
    "iconik.host": _after_host,
    "iconik.worker_enabled": _wake_worker,
    "iconik.machine_name": lambda old, new, instance=None: remote.set_machine_alias(new, instance),
    "iconik.auto_transcribe": _wake_auto,
    "iconik.auto_audio": _wake_auto,
}


def reset_settings(keys, instance=None):
    """Zet instellingen terug op hun standaardwaarde. Alleen gewone instellingen; mounts en ondertitels hebben
    hun eigen weg. Daarna dezelfde stappen als na bewaren."""
    if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
        return {"ok": False, "error": transcribe.L("Niets om terug te zetten.", "Nothing to reset.")}
    unknown = [k for k in keys if k not in setting.SCHEMA or setting.SCHEMA[k].kind == "mapping"]
    if unknown:
        return {"ok": False, "error": transcribe.L("Onbekende instelling.", "Unknown setting."), "keys": unknown}
    try:
        instance = own_instance(keys, instance)
    except setting.InstanceError:
        return {"ok": False, "error": NO_INSTANCE()}
    old = {key: setting.get(key, instance) for key in keys}
    setting.reset(keys, instance)
    for key in keys:
        if key in AFTER_SAVE and old[key] != setting.get(key, instance):
            AFTER_SAVE[key](old[key], setting.get(key, instance), instance)
    return {"ok": True, "values": {key: setting.get(key, instance) for key in keys}}


def NO_INSTANCE():
    return transcribe.L("Kies eerst bij welke Iconik dit hoort.", "First choose which Iconik this belongs to.")


def own_instance(keys, instance):
    """Het exemplaar voor instellingen van een koppeling: het gegeven (als het bestaat), anders de enige Iconik.
    Instellingen van de app zelf hebben er geen nodig."""
    if not any(setting.SCHEMA[k].group in setting.INTEGRATIONS for k in keys if k in setting.SCHEMA):
        return None
    if instance and (instance in iconiks() or instance in premieres()):
        return instance
    if any(setting.SCHEMA[k].group == "premiere" for k in keys if k in setting.SCHEMA):
        found = premieres()
        return found[0] if found else None
    return items.iconik_source()


def _general_extra():
    return {"login": {"on": login_item_on(), "available": bundle_path() is not None}}


def _transcription_extra():
    local = (transcribe.LOCAL_SPEAKER_MODEL / "config.yaml").is_file()
    return {"model": settings.get("model", ""), "version": transcribe.APP_VERSION,
            "speakers": "lokaal" if local else "huggingface" if settings.get("hf_token") else "uit",
            "originals": refine.originals_info()}


# Wat het venster Instellingen per tab ophaalt: het schema (ook wat geavanceerd is), de waarden, wat iemand
# zelf heeft ingesteld en wat er verder op die tab staat maar geen instelling is.
icons = {}   # host van de Iconik-omgeving -> (het icoon als data:-adres of "", wanneer gezocht)
ICON_MAX_BYTES = 256 * 1024


def find_icon(host):
    """Op de achtergrond: zoekt op de startpagina van de Iconik-omgeving het apple-touch-icon (scherper) of anders
    het favicon, voor de lijst bij Integraties. Alleen een adres op dezelfde host telt; anders blijft het de stekker.
    Er komt zo geen logo van Iconik in de app zelf: het wordt bij het starten opgehaald en alleen in het geheugen
    gehouden, als data:-adres, zodat het venster het meteen toont zonder zelf nog naar Iconik te gaan."""
    found = ""
    try:
        page = requests.get(host + "/", timeout=8).text[:200000]
        links = re.findall(r"<link\b[^>]*>", page, re.I)
        for rel in ("apple-touch-icon", "icon", "shortcut icon"):
            for tag in links:
                if re.search(r"""rel\s*=\s*["']?""" + rel + r"""["'\s>]""", tag, re.I):
                    href = re.search(r"""href\s*=\s*["']([^"']+)""", tag, re.I)
                    url = urljoin(host + "/", href.group(1)) if href else ""
                    if url.startswith(host + "/"):
                        found = url
                        break
            if found:
                break
        if found:
            found = icon_data(found)
    except Exception as error:
        found = ""
        print(f"[{datetime.now():%H:%M:%S}] icoon van {host} niet gevonden: {type(error).__name__}")
    icons[host] = (found, time.time())


def icon_data(url):
    """Haalt het plaatje op en geeft het als data:-adres, of "" als het geen plaatje is of te groot."""
    response = requests.get(url, timeout=8)
    kind = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    body = response.content
    if not response.ok or not re.fullmatch(r"image/[a-z0-9.+-]{1,40}", kind) or not body or len(body) > ICON_MAX_BYTES:
        return ""
    return f"data:{kind};base64,{base64.b64encode(body).decode()}"


def integration_icon(instance=None):
    """Het icoon van de Iconik-omgeving als data:-adres, of None (dan de stekker). Zoekt het één keer op (bij het
    starten van de app, of als het adres verandert); lukte dat niet, dan na tien minuten opnieuw. Per host: twee
    koppelingen met hetzelfde adres delen het."""
    host = transcribe.api_host(instance or first_iconik())
    url, when = icons.get(host, (None, 0))
    if url is None or (not url and time.time() - when > 600):
        icons[host] = ("", time.time())   # wordt gezocht; niet nog een keer tegelijk
        threading.Thread(target=find_icon, args=(host,), daemon=True).start()
    return icons[host][0] or None


def _iconik_extra(instance=None):
    instance = instance or first_iconik()
    account, client_id = iconik_account(instance)
    worker = dict(remote.state_of(instance), enabled=worker_enabled(instance), machine=remote.machine_name(instance),
                  machine_alias=remote.alias_of(instance), computer=remote.computer_name(), awake=awake["on"])
    same = items.same_environment(instance) if instance else None
    return {"kind": "iconik", "instances": integration_rows(), "instance": instance,
            "name": iconik_name(instance) if instance else "Iconik",
            "auto_name": iconik_name(instance, own=False) if instance else "Iconik",
            "same_as": same, "same_as_name": iconik_name(same) if same else "",
            "buttons_removable": buttons_removable(instance) and account in ("gebruiker", "token"),
            "account": account, "user": bits(instance)["who"].get("name", ""),
            "has_client_id": bool(client_id), "actions": bits(instance)["actions"].get("state", "onbekend"),
            "mounts": mount_list(setting.get("iconik.mounts", instance), instance) if instance else [],
            "worker": worker, "icon": integration_icon(instance), "premiere_icon": premiere_icon()}


backfill = {"running": False, "written": 0, "kept": 0, "skipped": 0, "failed": 0, "done": False}


def _premiere_extra(instance=None):
    return {"kind": "premiere", "instances": integration_rows(), "instance": instance, "name": "Premiere",
            "has_iconik": bool(iconiks()), "backfill": dict(backfill),
            "icon": integration_icon(first_iconik()) if iconiks() else None, "premiere_icon": premiere_icon()}


def premiere_backfill():
    """Maak ze nu (Instellingen › Integraties › Premiere): een Premiere-bestand voor elk transcript op deze Mac
    dat er nog geen heeft. In een eigen draad: op de opslag kan dat lang duren. Wat er al staat, blijft zoals het is."""
    if not premieres():
        return {"ok": False, "error": transcribe.L("Er is geen Premiere-integratie.", "There is no Premiere integration.")}
    if backfill["running"]:
        return {"ok": True, "running": True}
    backfill.update(running=True, written=0, kept=0, skipped=0, failed=0, done=False)

    def run():
        try:
            for item, path in items.files(transcribe.TRANSCRIPTS_DIR, ".json"):
                try:
                    place = export_base(item, json.loads(path.read_text()))
                    exists = place is not None and Path(str(place) + ".premiere.json").exists()
                except (OSError, ValueError, Problem):
                    place, exists = None, False
                if place is None or exists:
                    backfill["skipped"] += 1   # media niet bereikbaar, of er staat er al een
                    continue
                for result in export_transcript(item):
                    key = {"written": "written", "kept": "kept", "failed": "failed"}.get(result.get("state"), "skipped")
                    backfill[key] += 1
        finally:
            backfill.update(running=False, done=True)
            print(f"[{datetime.now():%H:%M:%S}] Premiere-bestanden gemaakt: {backfill['written']}, "
                  f"overgeslagen {backfill['skipped']}, bleven staan {backfill['kept']}, mislukt {backfill['failed']}")

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True, "running": True}


def _files_extra():
    return {"watched": watch_view(),
            "elsewhere": [{"scope": scope, "name": Path(scope).name or scope, "target": target}
                          for scope, target in sorted(local_files.elsewhere().items())]}


def place_jobs(scope):
    """De opdrachten die op een plek wachten binnen dit bereik."""
    with jobs_lock:
        return [job for job in jobs if job.status == PLACE and job.path and Path(scope) in Path(job.path).parents]


def choose_place(number):
    """Kies een andere plek… bij een opdracht (of de groep waar hij in staat) die hier niet kan schrijven. De keuze geldt
    voor het hele bereik (de gevolgde map, het volume, of de map) en wordt onthouden. Daarna gaan de wachtende
    opdrachten de rij in; een transcript dat deze Mac al heeft, wordt alleen weggeschreven."""
    job = jobs.find(number)
    if job is None or not job.path:
        return {"ok": False}
    scope = local_files.scope_of(job.path)
    chosen = ask_folder(transcribe.L(f"Kies waar de transcripten van {Path(scope).name} komen",
                                            f"Choose where the transcripts of {Path(scope).name} go"))
    if not chosen:
        return {"ok": False, "cancelled": True}
    root = local_files.place_root(scope, chosen)
    problem = local_files.can_write(root)   # op de map waar het transcript echt komt, niet op de gekozen map
    if problem:
        return {"ok": False, "error": transcribe.L(f"Daar kan ook niet geschreven worden: {local_files.reason_text(problem)}.",
                                                    f"Cannot write there either: {local_files.reason_text(problem)}.")}
    setting.update("files.elsewhere", lambda current: current.__setitem__(scope, str(root)))
    print(f"[{datetime.now():%H:%M:%S}] andere plek gekozen voor een bereik")
    for waiting in place_jobs(scope):
        waiting.set(status="wachtend", message="")
        work.put(waiting)
    touch_jobs()
    return {"ok": True}


def cancel_place(number):
    """Annuleer: de opdrachten in dit bereik die op een plek wachten, gaan uit de lijst."""
    job = jobs.find(number)
    if job is None or not job.path:
        return {"ok": False}
    gone = 0
    for waiting in place_jobs(local_files.scope_of(job.path)):
        removed, _, _ = jobs.remove(waiting.n)
        gone += len(removed)
    save_jobs()
    return {"ok": True, "removed": gone}


def forget_place(scope):
    """Vergeet een gekozen andere plek (Instellingen › Bestanden). Wat er al geschreven is, blijft staan."""
    setting.update("files.elsewhere", lambda current: current.pop(scope, None))
    return {"ok": True}


SETTINGS_DATA = {"general": _general_extra, "transcription": _transcription_extra, "files": _files_extra,
                 "iconik": _iconik_extra, "premiere": _premiere_extra}


ADDABLE = ("iconik", "premiere")   # wat + bij Integraties kan toevoegen
SINGLE = ("premiere",)             # soorten waar er hooguit één van is: niets verschilt per exemplaar


def premieres():
    return setting.instances("premiere")


def add_integration(name="", kind="iconik"):
    """Een koppeling toevoegen (de knop + bij Integraties): een Iconik, met de naam uit het venster, of Premiere.
    Een naam gelijk aan de automatische wordt niet bewaard, zodat de nummering vanzelf klopt als er later een weggaat."""
    kind = kind or "iconik"
    if kind not in ADDABLE:
        return {"ok": False, "error": transcribe.L("Onbekende integratie.", "Unknown integration.")}
    if kind in SINGLE and setting.instances(kind):
        return {"ok": False, "error": transcribe.L("Die integratie staat er al.", "That integration is already there.")}
    connectors.load(kind)   # meldt de soort en zijn instellingen aan
    instance = setting.add_integration(kind)
    if kind != "iconik":
        print(f"[{datetime.now():%H:%M:%S}] integratie toegevoegd: {instance}")
        return {"ok": True, "id": instance}
    name = " ".join(str(name or "").split())[:40]
    if name and name != iconik_name(instance, own=False):
        setting.put("iconik.name", name, instance)
    print(f"[{datetime.now():%H:%M:%S}] integratie toegevoegd: {instance}")
    return {"ok": True, "id": instance}


def buttons_removable(instance):
    """Mag − de knoppen uit Iconik halen? Alleen als deze koppeling de knoppen van haar omgeving beheert en geen
    andere koppeling op deze Mac dezelfde omgeving gebruikt (die heeft ze nog nodig)."""
    if not instance or not items.shares_queue(instance):
        return False
    return not any(items.same_environment(other) == instance for other in iconiks() if other != instance)


def same_client(client_id, instance):
    """Een andere Iconik-koppeling met dezelfde client-ID, of None. Een client-ID is een app-registratie in één
    Iconik-omgeving, dus dezelfde client-ID is dezelfde omgeving. Zo weigert de app een dubbele koppeling al vóór
    het inlogscherm; double_environment vangt na het inloggen wat hier niet te zien is (een tweede app-registratie
    in dezelfde omgeving)."""
    wanted = (client_id or "").strip().lower()
    if not wanted:
        return None
    for other in iconiks():
        if other != instance and (setting.get("iconik.client_id", other) or "").strip().lower() == wanted:
            return other
    return None


def double_environment(instance):
    """Een tweede koppeling naar een Iconik-omgeving die hier al gekoppeld is, mag niet (keuze A, besloten 25 november,
    na het testen met twee koppelingen naar één omgeving). Pas na het inloggen weet de app welke omgeving het is.
    Geeft het eerder gekoppelde exemplaar met hetzelfde domein, of None. Is de omgeving niet op te halen, dan blijft
    de inlog staan; same_environment zorgt er dan nog voor dat de rij en de knoppen maar één keer meedoen."""
    try:
        user = client(instance).get("users/v1/users/current/")
    except Exception:
        return None
    domain = (user or {}).get("system_domain_id")
    if not items.valid_domain(domain):
        return None
    for other in iconiks():
        if other != instance and setting.noted(other, items.DOMAIN_KEY) == domain:
            return other
    remember_domain(user, instance)
    return None


def unused(instance):
    """Heeft deze koppeling nog niets op deze Mac: geen regels in de lijst, geen bestanden? Zo'n koppeling is net met
    + gemaakt en kan zonder vragen weer weg."""
    if any((job.item or "").startswith(instance + ":") for job in jobs):
        return False
    for root in (transcribe.TRANSCRIPTS_DIR, transcribe.WAVES_DIR, refine.DRAFTS_DIR):
        folder = Path(root) / instance
        if folder.is_dir() and any(folder.iterdir()):
            return False
    return True


def refuse_double(instance):
    """Na het inloggen: hoort deze koppeling bij een omgeving die al gekoppeld is, dan geen inlog bewaren. Een
    ongebruikte koppeling gaat dan weg, een gebruikte blijft uitgelogd staan. Geeft None als alles goed is, anders
    (het andere exemplaar, of de nieuwe koppeling weg is)."""
    other = double_environment(instance)
    if not other:
        return None
    transcribe.clear_login(instance)
    bits(instance)["who"].clear()
    bits(instance)["actions"].clear()
    removed = unused(instance) and remove_integration(instance).get("ok", False)
    print(f"[{datetime.now():%H:%M:%S}] inlog geweigerd: die Iconik-omgeving is al gekoppeld"
          + (" (nieuwe koppeling weggehaald)" if removed else ""))
    return other, removed


def remove_integration(instance_id, forget=False, buttons=False):
    """Een koppeling verwijderen (de knop − bij Integraties): uitloggen en de instellingen van die koppeling
    vergeten. Niet tijdens een opdracht. Transcripten in Iconik blijven altijd staan. Met `forget` ook alles wat
    deze Mac van die Iconik bewaart (kopieën, golfvormen, Refine, de regels in de lijst); met `buttons` eerst de
    knoppen uit Iconik (voor iedereen in die omgeving). Lukt dat laatste niet, dan gaat de rest door, met een
    melding (besloten 19 november: na een afgelopen abonnement is Iconik vaak niet meer bereikbaar)."""
    known = {item["id"]: item["type"] for item in setting.integrations()}
    if instance_id not in known:
        return {"ok": False, "error": transcribe.L("Deze integratie bestaat niet (meer).", "This integration does not exist (any more).")}
    if known[instance_id] != "iconik":
        # Premiere heeft geen inlog, wachtrij of knoppen: alleen de instellingen gaan weg. Wat er al naast de
        # media staat, blijft staan.
        setting.remove_integration(instance_id)
        print(f"[{datetime.now():%H:%M:%S}] integratie verwijderd: {instance_id}")
        return {"ok": True, "note": ""}
    if busy():
        return {"ok": False, "error": transcribe.L("Wacht tot de lopende opdracht klaar is.", "Wait until the running job has finished.")}
    note = ""
    if buttons and buttons_removable(instance_id):
        try:
            count = remove_actions(instance_id)
            print(f"[{datetime.now():%H:%M:%S}] knoppen uit Iconik gehaald: {count}")
        except Exception as error:
            print(f"Knoppen uit Iconik halen lukte niet: {type(error).__name__}: {str(error)[:200]}")
            note = transcribe.L("De knoppen konden niet uit Iconik worden gehaald (Iconik niet bereikbaar of geen rechten). "
                                "De koppeling is wel weg.",
                                "The buttons could not be removed from Iconik (Iconik not reachable or no rights). "
                                "The integration is gone.")
    if forget:
        rows = jobs.remove_source(instance_id)
        save_jobs()
        files = refine.forget_source(instance_id)
        print(f"[{datetime.now():%H:%M:%S}] van deze Mac verwijderd: {rows} regel(s), {files} bestand(en) van één integratie")
    transcribe.clear_login(instance_id)
    bits(instance_id)["who"].clear()
    bits(instance_id)["actions"].clear()
    _other_iconiks.pop(instance_id, None)
    remote.forget_lane(instance_id)
    setting.remove_integration(instance_id)
    _wake_worker(True, False, None)   # de werker ziet dat opdrachten op afstand nu uit staan
    print(f"[{datetime.now():%H:%M:%S}] integratie verwijderd: {instance_id}")
    return {"ok": True, "note": note}


def settings_data(group, instance=None):
    if group in ("iconik", "premiere"):
        # De tab Integraties: het gekozen exemplaar bepaalt de soort. Zonder keuze de eerste Iconik, en zonder
        # Iconik de Premiere-integratie als die er is.
        if instance in premieres() or (instance not in iconiks() and not iconiks() and premieres()):
            instance = instance if instance in premieres() else premieres()[0]
            return {"settings": setting.describe("premiere", advanced=True), "values": setting.values("premiere", instance),
                    "custom": setting.custom("premiere", instance), "extra": _premiere_extra(instance)}
        group = "iconik"
        instance = instance if instance in iconiks() else first_iconik()
        return {"settings": setting.describe(group, advanced=True), "values": setting.values(group, instance),
                "custom": setting.custom(group, instance), "extra": SETTINGS_DATA[group](instance)}
    return {"settings": setting.describe(group, advanced=True), "values": setting.values(group),
            "custom": setting.custom(group), "extra": SETTINGS_DATA[group]()}


def apply_settings(changes, instance=None):
    """Eén ingang voor elke wijziging uit het venster: {sleutel: waarde}. Alles wordt eerst gecontroleerd
    tegen het schema; mag één waarde niet, dan verandert er niets. Geeft {"ok": True, "values": ...} of
    {"ok": False, "errors": {sleutel: melding}, "error": de eerste melding}."""
    if not isinstance(changes, dict) or not changes:
        return {"ok": False, "errors": {}, "error": transcribe.L("Niets om te bewaren.", "Nothing to save.")}
    errors, cleaned = {}, {}
    for key, value in changes.items():
        spec = setting.SCHEMA.get(key) if isinstance(key, str) else None
        if spec is None:
            errors[str(key)] = transcribe.L("Onbekende instelling.", "Unknown setting.")
            continue
        if spec.kind == "mapping":   # mounts en ondertitels hebben hun eigen weg (mappenkiezer, Refine)
            errors[key] = transcribe.L("Deze instelling verandert elders.", "This setting is changed elsewhere.")
            continue
        if key == "iconik.machine_name" and isinstance(value, str):
            value = remote.clean_alias(value)   # zoals altijd: leesbare tekens, niet te lang
        try:
            cleaned[key] = setting.clean(key, value)
        except setting.SettingError as error:
            errors[key] = error.message()
    try:
        instance = own_instance(list(cleaned), instance)
    except setting.InstanceError:
        return {"ok": False, "errors": {}, "error": NO_INSTANCE()}
    if "iconik.machine_name" in cleaned and busy():
        # Niet tijdens een opdracht: het asset staat dan onder de oude naam op "bezig", en de werker herkent
        # zijn eigen werk aan die naam.
        errors["iconik.machine_name"] = transcribe.L("Wacht tot de lopende opdracht klaar is.",
                                                     "Wait until the running job has finished.")
    if cleaned.get("iconik.client_id") and instance:
        other = same_client(cleaned["iconik.client_id"], instance)
        if other:
            errors["iconik.client_id"] = transcribe.L(
                f"Deze client-ID hoort bij een omgeving die hier al gekoppeld is als {iconik_name(other)}.",
                f"This client ID belongs to an environment that is already linked here as {iconik_name(other)}.")
    if not errors and cleaned.get("iconik.iconik_language") in ("nl", "en"):
        try:
            set_labels_language(cleaned["iconik.iconik_language"], instance)
        except Exception as error:
            errors["iconik.iconik_language"] = str(error)[:300]
    if errors:
        return {"ok": False, "errors": errors, "error": next(iter(errors.values()))}
    old = {key: setting.get(key, instance) for key in cleaned}
    setting.put_many(cleaned, instance)
    for key, value in cleaned.items():
        if key in AFTER_SAVE:
            AFTER_SAVE[key](old[key], value, instance)
    return {"ok": True, "values": cleaned}


# --- de routes -------------------------------------------------------------------------------------------------
#
# Elke route staat één keer in ROUTES, met wie er bij mag. Handler hieronder doet de controles voor alle routes
# hetzelfde; een route hoeft dat dus niet zelf te onthouden.
#
#   session    het verzoek moet van het venster komen (cookie) of van de app zelf (sleutel). Uit voor wat van
#              buiten komt: de knop in Iconik (heeft de sleutel in het pad), de terugkeer van het inloggen (heeft
#              zijn eigen state), het venster dat zich meldt (heeft SESSION) en een tweede start van de app.
#   protected  verandert iets: alleen als POST en met de header X-Local-Transcribe, die een andere webpagina niet
#              naar localhost kan meesturen. Een GET op zo'n route krijgt 405.
#   kind       window: het venster van de app; link: van buiten (Iconik, inloggen); app: een tweede start van
#              de app. API_PREFIX is gereserveerd voor een gedocumenteerde, versioneerde API (nog leeg).
#   errors     page: een fout wordt een pagina met de melding; json: {"error": ...}.

API_PREFIX = "/api/v1/"
KINDS = ("window", "link", "app", "api")


class Route:
    __slots__ = ("path", "methods", "handler", "session", "protected", "kind", "errors")

    def __init__(self, path, handler, methods, session, protected, kind, errors):
        self.path, self.handler, self.methods = path, handler, tuple(methods)
        self.session, self.protected, self.kind, self.errors = session, protected, kind, errors


ROUTES = {}
PREFIXES = {}     # routes waar na het pad nog iets komt (/transcribe/<sleutel>)


def route(path, methods=None, session=True, protected=False, kind="window", errors="page", prefix=False):
    """Legt een route vast. Zonder methods: POST als hij beschermd is, anders GET."""
    if kind not in KINDS or (kind == "api") != path.startswith(API_PREFIX):
        raise ValueError(f"route {path}: soort {kind}")

    def add(handler):
        table = PREFIXES if prefix else ROUTES
        if path in table:
            raise ValueError(f"route {path} staat er al")
        table[path] = Route(path, handler, methods or (("POST",) if protected else ("GET",)),
                            session, protected, kind, errors)
        return handler
    return add


def find_route(path):
    found = ROUTES.get(path)
    if found is None:
        found = next((r for p, r in PREFIXES.items() if path.startswith(p)), None)
    return found


def protected_paths():
    """De paden die iets veranderen (wat vroeger PROTECTED was)."""
    return {p for p, r in ROUTES.items() if r.protected}


class Request:
    """Wat een route nodig heeft van een verzoek: de query, de inhoud en de antwoorden van Handler."""

    def __init__(self, handler, url):
        self.handler, self.url, self.path = handler, url, url.path
        self.query = parse_qs(url.query)
        self.size = int(handler.headers.get("Content-Length") or 0)
        self._read = False

    def first(self, name):
        return self.query.get(name, [""])[0]

    def body(self):
        self._read = True
        return self.handler.rfile.read(self.size) if self.size else b""

    def drain(self):
        """Wat het venster toch meestuurt bij een route zonder inhoud: weg (hooguit 64 kB)."""
        if self.size and not self._read:
            self._read = True
            self.handler.rfile.read(min(self.size, 65536))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, page):
        body = page.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reply_json(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reply_bytes(self, body, kind):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, location):
        self.send_response(303)
        self.send_header("Location", location)
        self.end_headers()

    def host_ok(self):
        """Alleen verzoeken aan deze Mac zelf. Een webpagina die haar domeinnaam naar 127.0.0.1 laat
        wijzen (DNS-rebinding) stuurt haar eigen naam mee en komt er zo niet in."""
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in (f"localhost:{port}", f"127.0.0.1:{port}")

    def session_ok(self):
        """Komt dit verzoek van het venster (cookie) of van de app zelf (sleutel)? Zie SESSION bovenaan."""
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == SESSION_COOKIE and secrets.compare_digest(value.encode(), SESSION.encode()):
                return True
        given, key = self.headers.get(KEY_HEADER) or "", settings.get("key") or ""
        return bool(given and key) and secrets.compare_digest(given.encode(), key.encode())

    def header_ok(self):
        return self.headers.get("X-Local-Transcribe") == "1"

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def dispatch(self, method):
        """Dezelfde controles voor elke route, in deze volgorde: deze Mac, (bij POST) de header, de sessie,
        de bescherming, de methode."""
        url = urlparse(self.path)
        if not self.host_ok() or (method == "POST" and not self.header_ok()):
            return self.send_error(403)
        found = find_route(url.path)
        known = found is not None and method in found.methods   # een methode die de route niet kent: als onbekend
        if (not known or found.session) and not self.session_ok():
            return self.send_error(403)
        if found is not None and found.protected and not self.header_ok():
            return self.send_error(403)
        if not known:
            if method == "GET" and found is not None and found.protected:
                self.send_response(405)
                self.send_header("Allow", "POST")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            if method == "POST":
                return self.send_error(404)
            return self.reply(404, "Niet gevonden.")
        request = Request(self, url)
        try:
            return found.handler(self, request)
        except Exception as error:
            return self.failed(found, url, error)
        finally:
            request.drain()

    def failed(self, found, url, error):
        if found.errors == "json":
            if isinstance(error, (refine.RefineError, Problem, ValueError, KeyError, TypeError)):
                return self.reply_json({"error": str(error) or type(error).__name__})
        elif isinstance(error, Problem):
            return self.reply(200, status_page(str(error)))
        # Geen netwerk of een onverwachte fout: een pagina met de fout, geen verbroken verbinding.
        print(f"Fout bij {url.path}: {type(error).__name__}: {error}")
        try:
            return self.reply(500, status_page(f"{type(error).__name__}: {error}"))
        except Exception:
            pass

    def finish_login(self, code, state, error):
        verifier, instance = pending_login.pop(state, (None, None))
        back = pending_back.pop(state, None)
        if back and (error or not verifier or not code):
            return self.redirect(back + "&login=failed")
        if error:
            return self.reply(200, status_page(transcribe.L(f"Iconik gaf geen toegang ({error}).", f"Iconik denied access ({error}).")))
        if not verifier or not code:
            return self.reply(200, status_page(transcribe.L("Deze inlog is verlopen of hoort niet bij deze app. Probeer opnieuw.",
                                                            "This login has expired or does not belong to this app. Try again.")))
        transcribe.finish_login(code, verifier, instance)
        bits(instance)["who"].clear()
        bits(instance)["actions"].clear()
        double = refuse_double(instance) if instance and len(iconiks()) > 1 else None
        if double:
            other, removed = double
            if back:
                shown = other if removed else instance
                return self.redirect(f"/settings-window?tab=integrations&instance={shown}&login=double&same={other}"
                                     + ("&removed=1" if removed else ""))
            return self.reply(200, status_page(transcribe.L(
                f"Die Iconik-omgeving is hier al gekoppeld als {iconik_name(other)}. Er is niet opnieuw ingelogd.",
                f"That Iconik environment is already linked here as {iconik_name(other)}. Nothing was logged in.")))
        print("Ingelogd bij Iconik.")
        waiting, pending_ids[:] = list(pending_ids), []
        if waiting:
            queue_request(waiting)
        return self.redirect(back or "/")


def _ok(handler):
    return handler.reply_json({"ok": True})


def _json_body(handler, request, limit, minimum=0):
    """De inhoud als JSON, of None als die te groot is (dan is er al 413 gestuurd)."""
    if not minimum <= request.size <= limit:
        handler.send_error(413)
        return None
    return json.loads(request.body())


# --- het venster: pagina's en gegevens

@route("/")
def _page_jobs(h, r):
    return h.reply(200, status_page())


@route("/state")
def _state(h, r):
    activity["poll"] = time.time()
    return h.reply_json(app_state())


@route("/settings-window")
def _page_settings(h, r):
    return h.reply(200, settings_page())


@route("/settings-data")
def _settings_data(h, r):
    group = r.first("group")
    if group not in SETTINGS_DATA:
        return h.send_error(404)
    return h.reply_json(settings_data(group, r.first("instance") or None))


@route("/window/open", session=False)
def _window_open(h, r):
    """Het venster van de app meldt zich met SESSION en krijgt de cookie. Daarna gaat het naar de app,
    of naar de pagina in next (alleen een eigen pad, nooit een ander adres)."""
    token, target = r.first("t"), r.first("next")
    if not secrets.compare_digest((token or "").encode(), SESSION.encode()):
        return h.send_error(403)
    if not target.startswith("/") or target.startswith("//") or "\\" in target or any(ord(c) < 32 for c in target):
        target = "/"
    h.send_response(303)
    h.send_header("Location", target)
    # Lax: de cookie gaat mee als Iconik na het inloggen terugstuurt naar /oauth/callback en door naar /.
    h.send_header("Set-Cookie", f"{SESSION_COOKIE}={SESSION}; Path=/; HttpOnly; SameSite=Lax")
    h.send_header("Cache-Control", "no-store")
    h.end_headers()


# --- een tweede start van de app: kijken of er al een exemplaar draait en het venster naar voren halen.
# Open zonder sessie voor een oudere versie van de app die de sleutel nog niet meestuurt; ze geven niets prijs.

@route("/window/state", session=False, kind="app")
def _window_state(h, r):
    # Zonder sessie alleen dat de app er is, niet welke pagina openstaat.
    return h.reply_json(window_state if h.session_ok() else {"ok": True})


@route("/window/show", methods=("GET", "POST"), session=False, protected=True, kind="app")
def _window_show(h, r):
    # De app vraagt het venster een pagina te tonen en naar voren te komen. Ook nog als GET (oudere versies).
    page = r.first("page")
    refine_page = re.fullmatch(r"/refine\?item=(iconik-[0-9a-f]{6}|local)(:|%3A)[A-Za-z0-9_-]{1,64}", page or "") \
        or re.fullmatch(r"/refine\?asset=[0-9a-fA-F-]{8,64}", page or "")   # een oudere versie van de app
    window_state["page"] = page if page == "/login" or refine_page else "/"
    window_state["n"] += 1
    if show_hook:
        show_hook(window_state["page"])
    return h.reply_json(window_state)


# --- het venster: wat iets verandert

@route("/settings", protected=True)
def _settings(h, r):
    # {sleutel: waarde, ...} als JSON, alles of niets.
    if not r.size:
        return h.reply(404, "Niet gevonden.")
    if r.size > 16384:
        return h.send_error(413)
    try:
        changes = json.loads(r.body())
    except ValueError:
        return h.reply_json({"ok": False, "errors": {}, "error": "json"})
    return h.reply_json(apply_settings(changes, r.first("instance") or None))


@route("/settings/reset", protected=True)
def _settings_reset(h, r):
    # {"keys": [...]}: terug naar de standaardwaarde ("Terug naar aanbevolen" in Instellingen).
    try:
        data = _json_body(h, r, 4096, minimum=1)
        if data is None:
            return None
        keys = data.get("keys")
    except (ValueError, AttributeError):
        keys = None
    return h.reply_json(reset_settings(keys, r.first("instance") or None))


@route("/window/title", protected=True)
def _window_title(h, r):
    # {"title": tekst}: de titel van het venster Instellingen volgt de tab.
    try:
        data = _json_body(h, r, 1024, minimum=1)
        if data is None:
            return None
        title = data.get("title")
    except (ValueError, AttributeError):
        title = None
    if not isinstance(title, str) or not title.strip():
        return h.reply_json({"ok": False})
    if title_hook:
        title_hook(" ".join(title.split())[:60])
    return _ok(h)


@route("/window/settings", protected=True)
def _window_settings(h, r):
    # Het venster Instellingen openen, eventueel op een tab.
    tab = r.first("tab")
    if settings_hook:
        settings_hook(tab if tab in SETTINGS_TABS else None)
    return _ok(h)


@route("/mount/change", protected=True)
def _mount_change(h, r):
    change_mount(r.first("id"), instance=r.first("instance") if r.first("instance") in iconiks() else None)
    return _ok(h)


@route("/mount/remove", protected=True)
def _mount_remove(h, r):
    change_mount(r.first("id"), remove=True, instance=r.first("instance") if r.first("instance") in iconiks() else None)
    return _ok(h)


@route("/update/install", protected=True)
def _update_install(h, r):
    install_update()
    return _ok(h)


@route("/update/open", protected=True)
def _update_open(h, r):
    if update.get("url"):
        system.open_url(update["url"])  # in de gewone browser, niet in het venster
    return _ok(h)


@route("/worker", protected=True)
def _worker(h, r):   # alleen "Nu hervatten"; aan en uit gaat via POST /settings
    if r.first("value") == "resume":
        wanted = r.first("instance")
        for instance in ([wanted] if wanted in iconiks() else iconiks() or [None]):
            remote.resume(instance)
        remote.wake.set()
    return _ok(h)


@route("/login-item", protected=True)
def _login_item(h, r):   # opstarten bij inloggen op de Mac; /login is inloggen bij Iconik
    if r.first("value") in ("on", "off"):
        set_login_item(r.first("value") == "on")
    return _ok(h)


@route("/asset/open", protected=True)
def _asset_open(h, r):
    # Het asset in Iconik, in de gewone browser. Alleen een asset-ID: geen willekeurige adressen openen.
    asset_id = r.first("id")
    item = r.first("item")
    source = items.source(item) if items.is_iconik(item) else None
    if items.is_iconik(item):
        asset_id = items.asset_id(item)
    if re.fullmatch(r"[0-9a-fA-F-]{8,64}", asset_id or ""):
        system.open_url(f"{transcribe.api_host(source or first_iconik())}/asset/{asset_id}")
    return _ok(h)


@route("/actions/install", protected=True)
def _actions_install(h, r):
    install_actions(r.first("instance") if r.first("instance") in iconiks() else None)
    return _ok(h)


@route("/log/clear", protected=True)
def _log_clear(h, r):
    return h.reply_json({"ok": bool(clear_log_hook and clear_log_hook())})


@route("/jobs/remove", protected=True)
def _jobs_remove(h, r):
    try:
        number = int(r.first("n"))
    except ValueError:
        return h.reply_json({"ok": False, "error": "n"})
    return h.reply_json(remove_jobs(number, everything=r.first("all") == "1", sidecars=r.first("beside") == "1"))


@route("/local/wipe", protected=True)
def _local_wipe(h, r):
    # Toch wissen: na een tweede bevestiging, alleen met het kenmerk van remove_jobs.
    return h.reply_json(wipe_beside(r.first("token")))


@route("/integrations/remove", protected=True)
def _integrations_remove(h, r):
    return h.reply_json(remove_integration(r.first("id"), forget=r.first("forget") == "1", buttons=r.first("buttons") == "1"))


@route("/premiere/backfill", protected=True)
def _premiere_backfill(h, r):
    return h.reply_json(premiere_backfill())


@route("/integrations/add", protected=True)
def _integrations_add(h, r):
    return h.reply_json(add_integration(r.first("name") or "", r.first("kind") or "iconik"))


@route("/local/add", protected=True)
def _local_add(h, r):
    # {"paths": [absolute paden]} als JSON. De vingerafdrukken in een eigen draad: op een netwerkvolume duurt dat.
    data = _json_body(h, r, 1024 * 1024, minimum=2)
    if data is None:
        return None
    paths = data.get("paths") if isinstance(data, dict) else None
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths) or len(paths) > 5000:
        return h.reply_json({"ok": False, "error": "paths"})
    threading.Thread(target=add_local, args=(paths,), daemon=True, name="toevoegen").start()
    return h.reply_json({"ok": True, "count": len(paths)})


choose_files_hook = None  # de app zet hier het venster om bestanden te kiezen (geeft een lijst paden)
folder_hook = None        # idem: een map kiezen (prompt, begin), het open-venster van de app zelf; None bij annuleren


def ask_folder(prompt, start=None):
    """Een map laten kiezen. In de app met zijn eigen open-venster (meteen, met de vraag erin); zonder app (de terminal,
    tests) via system.ask_folder. Dat laatste deed er in de app seconden over (gezien 26 november)."""
    if folder_hook is not None:
        return folder_hook(prompt, start)
    return system.ask_folder(prompt, start)


@route("/local/choose", protected=True)
def _local_choose(h, r):
    # Kies bestanden…: het venster van macOS, daarna in de rij (in een draad: vingerafdrukken).
    paths = list(choose_files_hook() or []) if choose_files_hook else []
    if paths:
        threading.Thread(target=add_local, args=(paths,), daemon=True, name="toevoegen").start()
    return h.reply_json({"ok": True, "count": len(paths)})


@route("/local/reveal", protected=True)
def _local_reveal(h, r):
    # Toon in Finder, voor een lokale regel.
    try:
        job = jobs.find(int(r.first("n")))
    except ValueError:
        job = None
    if job is None or not job.path:
        return h.reply_json({"ok": False})
    system.reveal(job.path)
    return _ok(h)


@route("/folders/choose", protected=True)
def _folders_choose(h, r):
    # Map volgen… (lege lijst, Instellingen +): een map kiezen en volgen, met submappen.
    chosen = ask_folder(transcribe.L("Kies een map om te volgen", "Choose a folder to watch"))
    if not chosen:
        return h.reply_json({"ok": False, "cancelled": True})
    return h.reply_json(set_watch(chosen, True, subfolders=True))


@route("/folders/watch", protected=True)
def _folders_watch(h, r):
    # ?path=&on=1|0&subfolders=1|0: de knop Volgen bij een groep, − en Ook submappen in Instellingen.
    sub_value = r.first("subfolders")
    return h.reply_json(set_watch(r.first("path"), r.first("on") != "0",
                                  subfolders=None if sub_value == "" else sub_value == "1"))


@route("/folders/pause", protected=True)
def _folders_pause(h, r):
    # ?path=&on=1|0: Pauzeer en Hervat bij een groep.
    return h.reply_json(pause_watch(r.first("path"), r.first("on") != "0"))


@route("/local/place/choose", protected=True)
def _local_place_choose(h, r):
    try:
        return h.reply_json(choose_place(int(r.first("n"))))
    except ValueError:
        return h.reply_json({"ok": False})


@route("/local/place/cancel", protected=True)
def _local_place_cancel(h, r):
    try:
        return h.reply_json(cancel_place(int(r.first("n"))))
    except ValueError:
        return h.reply_json({"ok": False})


@route("/local/place/forget", protected=True)
def _local_place_forget(h, r):
    return h.reply_json(forget_place(r.first("scope")))


@route("/files/folder", protected=True)
def _files_folder(h, r):
    # In één map…: de map voor de transcripten kiezen, of met ?for=subtitles die voor de ondertitels.
    kind = "subtitle" if r.first("for") == "subtitles" else "transcript"
    prompt = (transcribe.L("Kies de map voor de ondertitels", "Choose the folder for the subtitles") if kind == "subtitle"
              else transcribe.L("Kies de map voor de transcripten", "Choose the folder for the transcripts"))
    chosen = ask_folder(prompt, setting.get(f"files.{kind}_folder") or None)
    if not chosen:
        return h.reply_json({"ok": False, "cancelled": True})
    setting.put_many({f"files.{kind}_folder": chosen, f"files.{kind}_place": "folder"})
    return _ok(h)


@route("/clear", protected=True)
def _clear(h, r):
    clear_finished()
    return _ok(h)


def iconik_instance(r):
    """Het Iconik-exemplaar uit ?instance= (moet bestaan), anders de enige Iconik."""
    wanted = r.first("instance")
    if wanted and wanted in setting.instances("iconik"):
        return wanted
    return items.iconik_source()


@route("/logout", protected=True)
def _logout(h, r):
    instance = iconik_instance(r)
    transcribe.clear_login(instance)
    bits(instance)["who"].clear()
    bits(instance)["actions"].clear()
    return _ok(h)


# --- inloggen bij Iconik

@route("/login")
def _login(h, r):
    instance = iconik_instance(r)
    other = same_client(setting.get("iconik.client_id", instance), instance) if instance and len(iconiks()) > 1 else None
    if other:   # al gekoppeld: niet eens naar het inlogscherm van Iconik
        if r.first("back") == "settings":
            return h.redirect(f"/settings-window?tab=integrations&instance={instance}&login=double&same={other}")
        return h.reply(200, status_page(transcribe.L(
            f"Die Iconik-omgeving is hier al gekoppeld als {iconik_name(other)}.",
            f"That Iconik environment is already linked here as {iconik_name(other)}.")))
    address, state, verifier = transcribe.start_login(instance)
    pending_login.clear()
    pending_back.clear()
    pending_login[state] = (verifier, instance)
    if r.first("back") == "settings":   # ingelogd vanuit Instellingen: daarna daar terug, niet naar /
        pending_back[state] = "/settings-window?tab=integrations" + (f"&instance={instance}" if instance else "")
    return h.redirect(address)


@route("/oauth/callback", session=False, kind="link")
def _oauth_callback(h, r):
    return h.finish_login(r.first("code"), r.first("state"), r.first("error"))


# --- de knop in Iconik: /transcribe/<sleutel>?asset_ids=...&collection_ids=...

def _transcribe(h, r):
    parts = r.path.strip("/").split("/")
    if parts[0] != "transcribe" or len(parts) > 2:
        return h.reply(404, "Niet gevonden.")
    given = parts[1] if len(parts) == 2 else r.first("key")
    if given != settings["key"]:
        print("Geweigerd: verzoek zonder geldige sleutel.")
        return h.reply(403, "Geen geldige sleutel.")
    request = (split_ids(r.query.get("asset_ids", [])), split_ids(r.query.get("collection_ids", [])), r.first("lt_domain"))
    source = items.iconik_for_domain(request[2])
    if source is not None and client(source) is None:
        # Eerst inloggen; de opdracht gaat daarna alsnog de rij in.
        pending_ids.append(request)
        if setting.get("iconik.client_id", source):
            return h.redirect(f"/login?instance={source}")
        return h.redirect("/")
    queue_request([request])
    # Doorsturen naar de statuspagina, zodat de sleutel uit de adresbalk verdwijnt
    # en verversen de opdracht niet opnieuw instuurt.
    return h.redirect("/")


route("/transcribe", session=False, kind="link")(_transcribe)
route("/transcribe/", session=False, kind="link", prefix=True)(_transcribe)


# --- Refine

@route("/refine")
def _page_refine(h, r):
    return h.reply(200, page_text(REFINE_FILE))


@route("/refine/originals")
def _refine_originals(h, r):   # de lijst in Instellingen
    return h.reply_json(refine.originals_list())


@route("/refine/originals/clear", protected=True, errors="json")
def _refine_originals_clear(h, r):
    refine.clear_originals()
    return _ok(h)


# --- de correctielijst (Instellingen › Woorden) ---

words = vocabulary.Store(transcribe.SUPPORT_DIR / "words.json", lambda: setting.get("refine.words_folder"),
                         system.computer_name)


def words_state():
    entries = words.entries()
    return {"entries": [vocabulary.to_dict(e) for e in vocabulary.active(entries)],
            "folder": setting.get("refine.words_folder"), "status": words.status}


def json_body(r, limit=65536):
    """De inhoud als JSON-object, of None (te groot of geen object)."""
    if r.size > limit:
        return None
    try:
        data = json.loads(r.body() or b"{}")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


@route("/words", errors="json")
def _words(h, r):
    return h.reply_json(words_state())


@route("/words/save", protected=True, errors="json")
def _words_save(h, r):
    data = json_body(r)
    entry = words.save(data) if data is not None else None
    if entry is None:
        return h.reply_json({"ok": False, "error": "entry"})
    return h.reply_json({"ok": True, "entry": vocabulary.to_dict(entry), **words_state()})


@route("/words/delete", protected=True, errors="json")
def _words_delete(h, r):
    data = json_body(r) or {}
    found = isinstance(data.get("id"), str) and words.delete(data["id"])
    return h.reply_json({"ok": bool(found), **words_state()})


@route("/words/import", protected=True, errors="json")
def _words_import(h, r):
    # De pagina leest het CSV-bestand zelf (een bestandskiezer in het venster) en stuurt de tekst.
    data = json_body(r, limit=4 * 1024 * 1024)
    if data is None or not isinstance(data.get("csv"), str):
        return h.reply_json({"ok": False, "error": "csv"})
    rows, skipped = vocabulary.from_csv(data["csv"])
    added, changed, same = words.add_many(rows)
    return h.reply_json({"ok": True, "added": added, "changed": changed, "same": same, "skipped": skipped[:20],
                         "skipped_count": len(skipped), **words_state()})


@route("/words/export", protected=True, errors="json")
def _words_export(h, r):
    name = transcribe.L("correctielijst.csv", "correction-list.csv")
    path = save_hook(str(Path.home() / "Desktop"), name) if save_hook else None
    if not path:
        return h.reply_json({"ok": False, "cancelled": True})
    try:
        Path(path).write_text(vocabulary.to_csv(words.entries()), encoding="utf-8-sig")
    except OSError as error:
        return h.reply_json({"ok": False, "error": "write", "detail": str(error)})
    return h.reply_json({"ok": True, "path": path})


@route("/words/folder", protected=True, errors="json")
def _words_folder(h, r):
    # Deel de lijst via een map…: een map kiezen; met {"clear": true} weer alleen op deze Mac. Kiezen voegt
    # meteen samen: de regels van deze Mac gaan de map in, die uit de map komen hierheen.
    data = json_body(r) or {}
    if data.get("clear") is True:
        setting.put("refine.words_folder", "")
        return h.reply_json({"ok": True, **words_state()})
    chosen = ask_folder(transcribe.L("Kies de gedeelde map voor de correctielijst",
                                     "Choose the shared folder for the correction list"),
                        setting.get("refine.words_folder") or None)
    if not chosen:
        return h.reply_json({"ok": False, "cancelled": True})
    setting.put("refine.words_folder", chosen)
    return h.reply_json({"ok": True, **words_state()})


def refine_route(path, methods=("GET",), limit=0):
    """Een route van Refine voor één item (?item=..., of een kaal ?asset=... van een oudere pagina: de enige
    Iconik). Geen geldig item geeft {"error": "asset"}; `limit`: de grootste inhoud die de route aanneemt."""
    def add(handler):
        def run(h, r):
            item = items.from_request(r.first("item"), r.first("asset"))
            if item is None:
                return h.reply_json({"error": "asset"})
            if r.size > limit:
                return h.send_error(413)
            return handler(h, r, item)
        route(path, methods=methods, protected="POST" in methods, errors="json")(run)
        return handler
    return add


@refine_route("/refine/view")
def _refine_view(h, r, item):
    return h.reply_json(refine.view(item))


@refine_route("/refine/chunk")
def _refine_chunk(h, r, item):
    body = refine.chunk(item, r.first("t") or 0, r.first("d") or refine.CHUNK_SECONDS, int(r.first("solo") or 0))
    return h.reply_bytes(body, "video/mp4")


@refine_route("/refine/waves")
def _refine_waves(h, r, item):
    body, fraction = refine.waves(item)
    if body is None:
        return h.reply_json({"fraction": fraction})
    return h.reply_bytes(body, "application/octet-stream")


@refine_route("/refine/originals/remove", methods=("POST",), limit=65536)
def _refine_original_remove(h, r, item):   # één origineel, uit de lijst in Instellingen
    refine.remove_original(item)
    return _ok(h)


@refine_route("/refine/draft", methods=("POST",), limit=refine.DRAFT_LIMIT)
def _refine_draft(h, r, item):
    if not r.size:
        return h.send_error(413)
    return h.reply_json({"saved_at": refine.save_draft(item, r.body())})


@refine_route("/refine/discard", methods=("POST",), limit=65536)
def _refine_discard(h, r, item):
    refine.discard_draft(item)
    return _ok(h)


@refine_route("/refine/save", methods=("POST",), limit=65536)
def _refine_save(h, r, item):
    result = refine.save_to_iconik(item, transcribe.APP_VERSION)
    export_transcript(item)   # Premiere krijgt de correctie
    return h.reply_json(result)


@refine_route("/refine/subtitles/preview", methods=("POST",), limit=4096)
def _subtitles_preview(h, r, item):
    return h.reply_json(refine.preview_subtitles(item, r.body()))


@refine_route("/refine/subtitles/make", methods=("POST",), limit=4096)
def _subtitles_make(h, r, item):   # ook het bewaarvenster, als iemand een andere plek kiest
    return h.reply_json(refine.make_subtitles(item, r.body(), save_hook))


@refine_route("/refine/subtitles/import", methods=("POST",), limit=4096)
def _subtitles_import(h, r, item):   # een bestaand .srt of .vtt inladen
    return h.reply_json(refine.import_subtitles(item, r.body(), open_hook))


@refine_route("/refine/subtitles/draft", methods=("POST",), limit=refine.DRAFT_LIMIT)
def _subtitles_draft(h, r, item):
    return h.reply_json({"saved_at": refine.save_subtitles(item, r.body())})


@refine_route("/refine/subtitles/write", methods=("POST",), limit=4096)
def _subtitles_write(h, r, item):
    return h.reply_json(refine.write_subtitles(item))


@refine_route("/refine/subtitles/write-as", methods=("POST",), limit=4096)
def _subtitles_write_as(h, r, item):
    return h.reply_json(refine.write_subtitles(item, save_hook, elsewhere=True))


@refine_route("/refine/subtitles/fit", methods=("POST",), limit=4096)
def _subtitles_fit(h, r, item):
    return h.reply_json(refine.fit_subtitles(item, r.body()))


@refine_route("/refine/subtitles/discard", methods=("POST",), limit=4096)
def _subtitles_discard(h, r, item):
    refine.discard_subtitles(item)
    return _ok(h)


def busy():
    """Loopt er een opdracht of staat er nog iets in de rij?"""
    return current[0] is not None or not work.empty()


def report_remote(job):
    """Zet het resultaat van een opdracht uit de rij terug in Iconik. Drie pogingen,
    want blijft de status op "bezig" staan, dan gaat het asset na een paar uur opnieuw de rij in."""
    for attempt in range(3):
        try:
            outcome = remote.report(job, log=say)
            if outcome == "requeued":
                # Het ligt niet aan het asset: het staat weer in de rij en een andere Mac pakt het op.
                with jobs_lock:
                    job.status = "teruggezet"
                    job.message = ((job.message or "").rstrip() + " "
                                   + transcribe.L("Terug in de rij voor een andere Mac.", "Back in the queue for another Mac.")).strip()
                save_jobs()
            return
        except Exception as error:
            print(f"Resultaat terugmelden mislukte ({attempt + 1}/3): {error}")
            time.sleep(5)


def say(text):
    """Een logregel in één schrijfactie. print() schrijft tekst en regeleinde apart, en dan kwam de
    regel van een andere draad er soms tussen: "===== asset =====Werker: asset ... aangenomen"."""
    sys.stdout.write(f"{text}\n")
    sys.stdout.flush()


def worker_enabled(instance=None):
    """Staan opdrachten op afstand aan voor deze Iconik (zonder: voor een van de Iconiks)? Alleen bij de eerste
    koppeling van een omgeving: een tweede koppeling naar dezelfde omgeving doet niet mee aan de rij (items.py)."""
    found = [instance] if instance else iconiks()
    return any(setting.get("iconik.worker_enabled", i) and items.shares_queue(i) for i in found if i in iconiks())


meter = resources.Meter(lambda: busy())   # meet pas zodra auto transcribe aan staat
awake = {"on": False, "process": None}


def auto_status_text():
    """Korte regel voor de menubalk over auto transcribe, of None als het uit staat."""
    a = remote.state.get("auto")
    if not a:
        return None
    offline = ", ".join(a.get("offline") or [])
    if a.get("ready"):
        if offline:
            return transcribe.L(f"Transcribeert automatisch, niet bereikbaar: {offline}",
                                f"Transcribing automatically, not reachable: {offline}")
        return transcribe.L("Wacht op opdrachten, transcribeert automatisch", "Waiting for jobs, transcribing automatically")
    v = a.get("values") or {}
    def n(key):
        return "?" if v.get(key) is None else f"{v[key]:.0f}"
    why = {"power": transcribe.L("op batterij", "on battery"),
           "memory": transcribe.L(f"te weinig geheugen vrij ({n('free_gb')} GB)", f"not enough memory free ({n('free_gb')} GB)"),
           "pressure": transcribe.L("geheugendruk hoog", "memory pressure high"),
           "measuring": transcribe.L("meet nog hoe druk de Mac is", "still measuring how busy the Mac is"),
           "cpu": transcribe.L(f"CPU {n('cpu')}% bezet", f"CPU {n('cpu')}% in use"),
           "gpu": transcribe.L(f"GPU {n('gpu')}% bezet", f"GPU {n('gpu')}% in use"),
           "storage": transcribe.L("geen opslag (ISG) gekoppeld", "no storage (ISG) connected"),
           "checking": transcribe.L("kijkt of de opslag (ISG) bereikbaar is", "checking whether the storage (ISG) is reachable"),
           "offline": transcribe.L(f"opslag (ISG) niet bereikbaar ({offline})", f"storage (ISG) not reachable ({offline})")}.get(a.get("reason"), a.get("reason") or "")
    return transcribe.L(f"Automatisch: wacht, {why}", f"Automatic: waiting, {why}")


quit_after = threading.Event()   # Cmd+Q met "Na deze opdracht": niets nieuws oppakken, daarna afsluiten
quit_asking = threading.Event()  # de vraag bij Cmd+Q staat open: ook dan niets nieuws, de keuze komt zo
quit_hook = None                 # het venster zet hier de functie die de app afsluit


def request_quit():
    """De lopende opdracht is klaar en de gebruiker wilde daarna afsluiten."""
    print(f"[{datetime.now():%H:%M:%S}] opdracht klaar, de app sluit af zoals gevraagd")
    if quit_hook is not None:
        quit_hook()


def worker_may_take(instance=None):
    """De werker mag opdrachten uit de rij (en automatische) oppakken: aan, en niet aan het afsluiten.
    Ook niet zolang de vraag bij Cmd+Q openstaat: anders werd de lopende opdracht klaar terwijl de vraag
    er stond, en claimde de werker alvast de volgende (gezien 23 oktober)."""
    return worker_enabled(instance) and not quit_after.is_set() and not quit_asking.is_set()


RELEASE_AFTER = 120   # met auto aan: modellen pas vrijgeven na zoveel seconden zonder opdracht


def auto_active(instance=None):
    """Staat automatisch transcriberen aan (voor deze Iconik, of voor een van de Iconiks)?"""
    found = [instance] if instance else iconiks()
    return any(worker_enabled(i) and setting.get("iconik.auto_transcribe", i) for i in found)


def release_models_now():
    try:
        transcribe.release_models()
        transcribe.memory_report("vrijgeven")
    except Exception as error:
        print(f"Modellen vrijgeven mislukte: {error}")


def release_later(done_at, wait=RELEASE_AFTER, sleep=time.sleep):
    """Geeft de modellen vrij als er sinds `done_at` geen opdracht meer is geweest. Is er intussen een
    opdracht geweest (of loopt er een), dan doet deze draad niets: die opdracht regelt het zelf."""
    sleep(wait)
    if activity["done"] == done_at and not busy():
        release_models_now()


def want_awake():
    """Systeemslaap tegenhouden tijdens elke opdracht, en met auto transcribe aan op netstroom ook
    tussen opdrachten: anders valt de Mac na zijn eigen slaaptimer in slaap voordat er ooit ruimte is.
    Het scherm mag wel uit. Op batterij tussen opdrachten niets extra."""
    if busy():
        return True
    if quit_after.is_set():
        return False
    return auto_active() and resources.on_mains_power() is True


def keep_awake(want=want_awake, interval=10, once=False):
    """Houdt de computer wakker of laat hem weer slapen (system.keep_awake_command; stopt vanzelf als deze app wegvalt)."""
    while True:
        try:
            on = bool(want())
            process = awake["process"]
            if on and (process is None or process.poll() is not None):
                awake["process"] = subprocess.Popen(system.keep_awake_command(os.getpid()),
                                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                print(f"[{datetime.now():%H:%M:%S}] Computer blijft wakker")
            elif not on and process is not None:
                process.terminate()
                process.wait(timeout=5)
                awake["process"] = None
                print(f"[{datetime.now():%H:%M:%S}] Mac mag weer slapen")
            awake["on"] = awake["process"] is not None
        except Exception as error:   # het commando ontbreekt of iets anders: dan maar niet wakker houden
            awake["on"] = False
            print(f"Wakker houden: {error}")
            if not once:
                time.sleep(300)
        if once:
            return
        time.sleep(interval)


STORAGE_CHECK = 30     # met auto aan: zo vaak kijken of de opslag (ISG) nog gekoppeld is
STORAGE_TIMEOUT = 5    # een netwerkkoppeling die zo lang niet antwoordt telt als weg
STORAGE_RECHECK = 15   # net weg (of opstarten): zo snel nog eens kijken voordat er een waarschuwing komt
storage = {"offline": [], "checked": 0.0, "warned": []}   # storage-ID's; "warned": waarvoor de waarschuwing al kwam
# Wat de statusstrook in het venster toont, ook met auto uit: de storage-ID's die bij de laatste blik niet bereikbaar
# waren, of None zolang er nog niet gekeken is. Alleen voor de weergave: geen meldingen, geen invloed op de werker.
seen = {"offline": None, "looked": []}
storage_wake = threading.Event()
storage_hook = None    # het venster zet hier een functie(soort, namen): "startup", "lost" of "back"
storage_pending = []   # waarschuwingen van voor het venster er was
_storage_checks = {}   # pad -> draad van een controle die nog hangt


def all_mounts():
    """De mount points van alle Iconiks samen: {storage-ID: map}. Storage-ID's zijn UUID's van Iconik en botsen niet
    tussen omgevingen; twee koppelingen naar dezelfde omgeving delen hun storages (de eerste wint)."""
    found = {}
    for instance in iconiks():
        for storage_id, path in setting.get("iconik.mounts", instance).items():
            found.setdefault(storage_id, path)
    return found


def storage_labels(storage_ids):
    """Namen voor in een melding: de naam van de ISG in Iconik, anders het mount point."""
    mounts = all_mounts()
    return [storage_names.get(storage_id) or mounts.get(storage_id) or storage_id for storage_id in storage_ids]


def path_reachable(path, timeout=STORAGE_TIMEOUT):
    """mount_reachable met een tijdslimiet. Een stat op een netwerkkoppeling die niet meer antwoordt kan
    minuten hangen; die draad laten we lopen en zolang hij hangt telt het pad als weg (geen stapel draden)."""
    hanging = _storage_checks.get(path)
    if hanging is not None and hanging.is_alive():
        return False
    box = {}

    def look():
        try:
            box["ok"] = transcribe.mount_reachable(path)
        except OSError:
            box["ok"] = False
    thread = threading.Thread(target=look, daemon=True, name="opslag-check")
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        _storage_checks[path] = thread
        return False
    _storage_checks.pop(path, None)
    return bool(box.get("ok"))


def warn_storage(kind, storage_ids):
    names = storage_labels(storage_ids)
    say(f"[{datetime.now():%H:%M:%S}] opslag (ISG) " + {"startup": "niet bereikbaar bij opstarten",
        "lost": "verbinding kwijt", "back": "weer bereikbaar"}[kind] + ": " + ", ".join(names))
    if storage_hook is not None:
        storage_hook(kind, names)
    else:
        storage_pending.append((kind, names))


def check_storage(state):
    """Een keer kijken. `state` houdt bij wat de vorige keer weg was en hoeveelste ronde dit is.
    De lijst voor de werker (storage["offline"]) gaat meteen mee: een opslag die weg is, pakt hij niet.
    De waarschuwing pas als hij twee keer achter elkaar weg is: een korte hapering geeft geen melding,
    en bij inloggen koppelt macOS netwerkschijven vaak pas na een paar seconden.
    Geeft het aantal seconden tot de volgende ronde."""
    mounts = all_mounts()
    offline = [storage_id for storage_id, path in mounts.items() if not path_reachable(path)]
    storage["offline"] = offline
    storage["checked"] = time.time()
    seen.update(offline=offline, looked=list(mounts))
    warned = [storage_id for storage_id in storage["warned"] if storage_id in mounts]
    new = [storage_id for storage_id in offline if storage_id in state["suspect"] and storage_id not in warned]
    back = [storage_id for storage_id in warned if storage_id not in offline]
    gone = [storage_id for storage_id in offline if storage_id not in state["suspect"] and storage_id not in warned]
    starting = state["round"] < 2      # opstarten, of auto ging net aan
    state["round"] += 1
    state["suspect"] = offline
    storage["warned"] = [storage_id for storage_id in warned if storage_id not in back] + new
    if gone and storage_hook is not None:
        storage_hook("gone", storage_labels(gone))   # alleen voor het venster: de gele balk staat er nu, nog geen melding
    if new:
        warn_storage("startup" if starting else "lost", new)
    if back:
        warn_storage("back", back)
        remote.wake.set()   # er is weer opslag: de werker kijkt meteen
    if new or back or offline != state.get("shown"):
        # Het venster leest de status van automatisch werk, die de werker anders pas bij zijn volgende ronde bijwerkt
        # (tot een halve minuut later dan de melding): nu meteen, voor elke Iconik.
        try:
            for instance in iconiks():
                auto_settings(instance)
        except Exception as error:
            print(f"Opslag bewaken (venster bijwerken): {error}")
        state["shown"] = offline
    # Net weg en nog geen melding: snel nog eens kijken, zodat de melding kort na de balk komt.
    pending = [storage_id for storage_id in offline if storage_id not in storage["warned"]]
    return STORAGE_RECHECK if pending else STORAGE_CHECK


def look_storage():
    """Stil kijken, voor de statusstrook: welke opslag (ISG) nu niet bereikbaar is. Met dezelfde tijdslimiet als
    check_storage, maar zonder meldingen en zonder dat de werker er iets mee doet."""
    mounts = all_mounts()
    seen.update(offline=[storage_id for storage_id, path in mounts.items() if not path_reachable(path)], looked=list(mounts))


def storage_view():
    """Voor het venster: {"checked": elk mount point is al bekeken, "offline": namen van wat niet bereikbaar is}."""
    mounts = all_mounts()
    offline = seen["offline"]
    if offline is None or any(storage_id not in seen["looked"] for storage_id in mounts):
        if offline is not None:
            storage_wake.set()     # een nieuw mount point: meteen kijken
        return {"checked": False, "offline": []}
    return {"checked": True, "offline": storage_labels([storage_id for storage_id in offline if storage_id in mounts])}


def watch_storage():
    """Draait altijd. Met auto transcribe aan: kijken, waarschuwen en de werker bijsturen (check_storage). Met auto
    uit alleen stil kijken voor de statusstrook (look_storage)."""
    state = {"round": 0, "suspect": []}
    while True:
        wait = STORAGE_CHECK
        try:
            if auto_active():
                wait = check_storage(state)
            else:
                if storage["warned"] and storage_hook is not None:
                    storage_hook("back", [])   # auto staat uit: waarschuwing weghalen
                storage.update(offline=[], checked=0.0, warned=[])
                state.update(round=0, suspect=[], shown=[])
                look_storage()
        except Exception as error:
            print(f"Opslag bewaken: {error}")
        storage_wake.wait(wait)
        storage_wake.clear()


def auto_settings(instance=None):
    """Voor de werker: de instellingen van auto transcribe van een Iconik (zonder: de eerste) als die aan staat en er
    op deze Mac ruimte is, anders None. Wat de meter vond staat in de status van die Iconik (remote.state_of), voor
    het venster. De grenzen (transcription.auto_min_free_gb, auto_max_cpu, auto_max_gpu en iconik.auto_max_minutes)
    staan in het schema als geavanceerd: bewust niet in het gewone venster."""
    instance = instance or first_iconik()
    state = remote.state_of(instance)
    if not instance or not setting.get("iconik.auto_transcribe", instance):
        state["auto"] = None
        return None
    mounts = setting.get("iconik.mounts", instance)
    offline = [storage_id for storage_id in storage["offline"] if storage_id in mounts]
    storages = [storage_id for storage_id in mounts if storage_id not in offline]
    meter.start()
    if not mounts:
        ready, reason, values = False, "storage", {}
    elif not storage["checked"]:
        ready, reason, values = False, "checking", {}   # nog niet gekeken of de opslag er is: niets oppakken
        storage_wake.set()
    elif not storages:
        ready, reason, values = False, "offline", {}
    else:
        limits = {key: setting.get(f"transcription.{key}") for key in resources.DEFAULTS}
        ready, reason, values = meter.check(limits)
    state["auto"] = {"ready": ready, "reason": reason,
                     "values": {k: round(v, 1) if isinstance(v, float) else v for k, v in values.items()}}
    if offline and storage["checked"]:
        state["auto"]["offline"] = storage_labels(offline)
    if not ready:
        return None
    return {"storages": storages, "audio": setting.get("iconik.auto_audio", instance),
            "max_minutes": setting.get("iconik.auto_max_minutes", instance)}


class AppHost(connectors.Host):
    """Wat de app de connectors geeft, met wat alleen de app weet: of deze Mac nu werk mag aannemen."""

    def may_take(self):
        return not busy() and worker_may_take()


def worker_languages(instance=None):
    """(taal van het detailveld, taal van de labels in Iconik). De labels volgen de app tot iemand
    een taal kiest: ze gelden voor iedereen in deze Iconik-omgeving, dus ze wisselen niet vanzelf mee."""
    chosen = setting.get("iconik.iconik_language", instance or first_iconik()) if (instance or first_iconik()) else ""
    return transcribe.app_language(), chosen if chosen in ("nl", "en") else transcribe.app_language()


LOGIN_MARKER = transcribe.SUPPORT_DIR / "login-start"  # de LaunchAgent legt dit neer, de app ruimt het op


def bundle_path():
    """De app zelf, alleen als dit de echte app is (niet bij `uv run serve.py`)."""
    res = os.environ.get("LOCALTRANSCRIBE_RES")
    return Path(res).parent.parent if res else None


def login_item_on():
    return system.login_item_on()


def set_login_item(on):
    """Opstarten bij inloggen aan of uit. Gaat in bij de volgende login."""
    system.set_login_item(on, bundle_path(), LOGIN_MARKER)



def stall_limit(job):
    """Hoe lang een opdracht niets mag melden. De sprekerherkenning meldt tussendoor niets en duurt
    bij lange audio langer, dus de grens groeit mee met de lengte."""
    return max(STALL_SECONDS, 0.5 * (job.duration or 0))


def progress_ok():
    """Vordert de lopende opdracht nog? Het eenmalige downloaden van het model beoordelen we niet."""
    job = current[0]
    if job is None or job.stage == "model":
        return True
    return time.monotonic() - last_progress[0] <= stall_limit(job)


def leave(code):
    save_jobs()
    os._exit(code)


def give_up_stalled(job):
    """Een vastgelopen draad is in Python niet te stoppen. De schone weg: de opdracht terugmelden
    (een andere Mac kan hem dan oppakken) en de app herstarten."""
    minutes = max(1, round((time.monotonic() - last_progress[0]) / 60))
    nl, en = ("minuut", "minute") if minutes == 1 else ("minuten", "minutes")
    message = transcribe.L(f"De opdracht meldde {minutes} {nl} niets meer en is gestopt.",
                           f"The job reported nothing for {minutes} {en} and was stopped.")
    print(f"HANGT: {job.asset_id} meldde {minutes} {nl} niets, de app herstart.", flush=True)
    job.set(abandoned=True, status="fout", local=True, message=message, finished=datetime.now())
    save_jobs()
    if job.remote:
        # Vaak is de verbinding juist de reden: niet langer dan 30 seconden wachten op het terugmelden.
        reporter = threading.Thread(target=report_remote, args=(job,), daemon=True)
        reporter.start()
        reporter.join(30)
    current[0] = None
    with work.mutex:
        work.queue.clear()   # anders blijft busy() waar en vraagt afsluiten om een bevestiging
    if restart_hook:
        restart_hook()
        time.sleep(STALL_GRACE)
    leave(0 if restart_hook else 3)


def watchdog():
    """Kijkt elke 30 seconden of de lopende opdracht nog vordert."""
    while True:
        time.sleep(30)
        job = current[0]
        if job is not None and current[0] is job and not progress_ok():
            give_up_stalled(job)


def worker():
    """Een asset tegelijk. Draait in een eigen draad, naast het venster."""
    while True:
        try:
            job = work.get(timeout=30)
        except queue.Empty:
            if settings.get("idle_exit") and not worker_enabled() and time.time() - max(activity["poll"], activity["done"]) > IDLE_EXIT:
                print(f"Geen opdrachten en geen venster sinds {IDLE_EXIT} s, de ontvanger stopt.", flush=True)
                os._exit(0)
            continue
        if job.status != "wachtend":   # gepauzeerd (of al gedaan via een tweede plek in de rij): overslaan
            with jobs_lock:
                job.prefetch = None
            continue
        job.set(status="bezig", started=datetime.now())
        touch_jobs()
        last_progress[0] = time.monotonic()
        current[0] = job

        def on_info(title, seconds, job=job):
            job.set(title=title or "", duration=seconds)
        say(f"\n===== {job.asset_id or job.title or job.item} =====")
        options = make_options(job)
        prepared = None
        with jobs_lock:
            box, job.prefetch = job.prefetch, None
        if box is not None:
            box["thread"].join()  # nog bezig met lezen: afwachten, niet dubbel lezen
            for line in box["lines"]:
                print(line)
            for kind, data in box["events"]:
                listen(kind, **data)
            prepared = box["result"]
            if prepared is not None:
                print("Audio was al vooruit gelezen.")
        try:
            if items.is_iconik(job.item) and client(items.source(job.item)) is None:
                raise Problem(transcribe.L("Niet ingelogd bij Iconik.", "Not logged in to Iconik."))
            result = transcribe.process_asset(options, settings["hf_token"], on_info, prepared)
            job.set(title=result["title"] or "", status="klaar",
                    message=f"{result['segments']} regels, {result['speakers']} spreker(s)",
                    result={"segments": result["segments"], "speakers": result["speakers"],
                            **({"written_only": True} if result.get("written_only") else {})})
        except transcribe.NeedsFolder as folder:
            job.set(status="fout", local=True,
                    message=transcribe.L(f"Het mount point van ISG {folder} is op deze Mac nog niet ingesteld.",
                                         f"The mount point of ISG {folder} is not set on this Mac yet."))
            print(f"FOUT: {job.message}")
        except Problem as problem:
            skipped = getattr(problem, "skip", False)
            status = PLACE if getattr(problem, "place", False) else "overgeslagen" if skipped else "fout"
            job.set(local=getattr(problem, "local", False), status=status, message=str(problem))
            print(f"{job.status.upper()}: {problem}")
        except Exception as error:  # de rij moet blijven lopen
            job.set(status="fout", message=f"{type(error).__name__}: {error}")
            print(f"FOUT: {job.message}")
        # Niet in een finally: daar is continue vanaf Python 3.14 een waarschuwing (PEP 765).
        if job.abandoned:
            continue   # de watchdog gaf deze opdracht al op en meldde hem terug
        refine.drop_session(job.item)   # Refine leest het nieuwe transcript, niet wat het nog van ervoor had
        if job.status == "klaar":
            auto_subtitles(job)
            export_transcript(job.item)
        if job.path and job.status in ("fout", "overgeslagen"):
            local_files.skip(job.path)   # een gevolgde map probeert dit bestand pas weer als het verandert
        job.set(finished=datetime.now())
        save_jobs()
        if job.remote:
            report_remote(job)
        current[0] = None
        activity["done"] = time.time()
        if quit_after.is_set():
            request_quit()
            continue
        remote.wake.set()   # de werker kijkt meteen of er iets ligt, niet pas over een minuut
        watch_wake.set()    # en de gevolgde mappen ook
        if work.empty():
            if auto_active():
                # Met auto aan komt de volgende opdracht meestal binnen een minuut: de modellen niet bij
                # elke korte clip opnieuw laden. Staat de Mac daarna stil, dan alsnog vrijgeven.
                threading.Thread(target=release_later, args=(activity["done"],), daemon=True).start()
            else:
                release_models_now()


def export_base(item, doc):
    """Waar bestanden van een export-koppeling (Premiere) komen, als pad zonder achtervoegsel. Lokaal: bij het
    transcript, met dezelfde basisnaam (ook clip.mxf, ook een andere plek uit stap 6d). Iconik: naast de media op de
    opslag. None als de media van een Iconik-asset niet bereikbaar is."""
    if items.source(item) == local_files.NAME:
        key = items.key(item)
        target, _ = local_files.target_for(local_files.media_path(key), key)
        return target.with_name(target.name[:-len(local_files.SUFFIX)])
    media = (doc.get("source") or {}).get("media") or ""
    try:
        if not media or not Path(media).is_file():
            return None
    except OSError:
        return None
    return Path(media).with_name(Path(media).stem)


def export_transcript(item):
    """Na een klare transcriptie en na opslaan in Refine: elke koppeling met export krijgt het transcript van deze Mac.
    Gaat het mis, dan blijft alles verder zoals het is; alleen dat bestand ontbreekt. Geeft de uitkomsten."""
    instances = connectors.instances("export")
    if not instances:
        return []
    try:
        doc = json.loads(items.path(transcribe.TRANSCRIPTS_DIR, item, ".json").read_text())
        place = export_base(item, doc)
    except (OSError, ValueError, Problem) as error:
        print(f"Premiere-bestand niet gemaakt: {type(error).__name__}")
        return []
    if place is None:
        print("Premiere-bestand niet gemaakt: de media is op deze Mac niet bereikbaar.")
        return []
    origin = "iconik" if items.is_iconik(item) else "local"
    results = []
    for instance in instances:
        try:
            result = connectors.call(instance, "export", doc=doc, base_path=str(place), origin=origin)
        except Exception as error:   # een koppeling mag de opdracht niet laten mislukken
            result = {"state": "failed", "detail": f"{type(error).__name__}: {error}"}
        if result.get("state") == "written":
            print(f"Premiere-bestand: {Path(result['path']).name}")
        elif result.get("state") == "kept":
            print(f"Premiere-bestand: {Path(result['path']).name} staat er al en is niet van deze app; blijft staan.")
        elif result.get("state") == "failed":
            print(f"Premiere-bestand niet gemaakt: {result.get('detail', '')}")
        results.append(result)
    return results


def auto_subtitles(job):
    """Ondertitels vanzelf na een lokale transcriptie, als dat aan staat (Instellingen › Bestanden, stap 6e). Gaat
    het mis, dan blijft de opdracht klaar: het transcript staat er, alleen de ondertitels niet."""
    if items.source(job.item) != local_files.NAME or not setting.get("files.subtitles"):
        return
    try:
        key = items.key(job.item)
        media = local_files.media_path(key)
        made = refine.auto_subtitles(job.item, str(local_files.subtitle_base(media, key)),
                                     setting.get("files.subtitle_formats"), setting.get("files.subtitle_rules"),
                                     media=str(media))
    except (Problem, refine.RefineError, OSError, ValueError) as error:
        print(f"Ondertitels niet gemaakt: {error}")
        job.set(result=dict(job.result or {}, subtitles={"error": str(error)}))
        return
    if made.get("kept"):
        print("Ondertitels: in Refine gemaakt of aangepast, die blijven staan.")
        summary = {"kept": True}
    else:
        files = made["files"]
        summary = {"cues": made["cues"], "warnings": made["fast"] + made["bad"], "bad": made["bad"],
                   "failed": [f["name"] for f in files if f["state"] == "failed"],
                   "exists": [f["name"] for f in files if f["state"] == "kept" and f["detail"] == "exists"]}
        print(f"Ondertitels: {made['cues']} stuks, {summary['warnings']} met een waarschuwing"
              + "".join(f", {f['name']} {f['state']}" for f in files))
    job.set(result=dict(job.result or {}, subtitles=summary))


def migrate_items():
    """Eenmalig (stap 4): de losse bestanden per asset in de map van de enige Iconik. Mag de start nooit tegenhouden."""
    try:
        items.migrate({"transcripts": transcribe.TRANSCRIPTS_DIR, "waves": transcribe.WAVES_DIR, "refine": refine.DRAFTS_DIR})
    except Exception as error:
        print(f"Bestanden per item verplaatsen lukte niet: {type(error).__name__}: {error}")


def start(model="mlx-community/whisper-large-v3-mlx", language=None, mount=None, port=PORT, idle_exit=False):
    """Start de ontvanger en de werkrij als draden. Gooit OSError als de poort al bezet is.

    `idle_exit`: stoppen zonder opdracht en zonder venster. Alleen voor gebruik vanuit de
    terminal; de app blijft open tot Cmd+Q.
    """
    settings.update(
        hf_token=os.environ.get("HF_TOKEN"), key=listener_key(), model=model,
        language=language, mount=mount, idle_exit=idle_exit)

    transcribe.LISTENER = listen
    for instance in iconiks():
        remote.set_machine_alias(setting.get("iconik.machine_name", instance), instance)
    migrate_items()
    load_jobs()
    atexit.register(save_jobs)
    threading.Thread(target=_saver, daemon=True, name="bewaren").start()
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="ontvanger").start()
    print(f"Luistert op http://localhost:{port}")
    for instance in iconiks() or [None]:
        connection = client(instance)
        print("Iconik: " + ("niet ingelogd" if connection is None else
                            "ingelogd als gebruiker" if connection.uses_login else "persoonlijk token"))
    if not transcribe.speaker_model_available(settings["hf_token"]):
        print("Let op: geen sprekermodel gevonden, sprekerherkenning staat uit.")
    threading.Thread(target=worker, daemon=True, name="werkrij").start()
    threading.Thread(target=watchdog, daemon=True, name="waker").start()
    threading.Thread(target=keep_awake, daemon=True, name="wakker").start()
    threading.Thread(target=watch_storage, daemon=True, name="opslag").start()
    threading.Thread(target=watch_folders, daemon=True, name="mappen").start()
    connectors.start_all(AppHost())
    for instance in iconiks():
        integration_icon(instance)   # alvast op de achtergrond, zodat het er staat als iemand Instellingen opent
    # Automatisch werk alleen opvragen als deze Mac vrij is: auto_settings zet ook de meter en de tekst in de
    # statusstrook, en die moeten tijdens een opdracht blijven zoals ze waren (zoals voor stap 5).
    remote.start(worker_may_take, add_job, log=say, healthy=progress_ok,
                 auto=lambda instance: None if busy() else auto_settings(instance))
    threading.Thread(target=check_update, daemon=True, name="update").start()
    return server


def main():
    """Los vanuit de terminal, zonder venster (om te testen)."""
    parser = argparse.ArgumentParser(description="Lokale ontvanger voor Iconik Custom Actions.")
    parser.add_argument("--model", default="mlx-community/whisper-large-v3-mlx")
    parser.add_argument("--language", help="Taalcode; standaard de keuze uit de voorkeuren, anders herkennen.")
    parser.add_argument("--mount", help="Lokaal pad van de storage, als dat afwijkt van Iconik.")
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args()
    start(args.model, args.language, args.mount, args.port, idle_exit=True)
    print("Ctrl+C om te stoppen")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\nGestopt.")


if __name__ == "__main__":
    main()
