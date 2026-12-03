#!/usr/bin/env python3
"""Local Transcribe for Iconik: de app. Eén proces met ontvanger, werkrij en venster.

Gestart door de launcher in Contents/MacOS. Links van het type iconiktranscribe://
komen binnen via de app-delegate (ook als de app er zelf door gestart wordt).
Venster sluiten verbergt het alleen; Cmd+Q stopt de app, met een waarschuwing
als er nog een opdracht loopt.
"""

import http.client
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

INTERNAL_NAME = "Local Transcribe for Iconik"   # zoals transcribe.INTERNAL_NAME; hier al nodig voor het importeren
RES = Path(os.environ.get("LOCALTRANSCRIBE_RES") or Path(__file__).resolve().parent.parent)  # Contents/Resources van de bundel
CODE_VERSION = os.environ.get("LOCALTRANSCRIBE_CODE")   # gezet door main.py als een code-update draait
SUPPORT = Path.home() / "Library" / "Application Support" / INTERNAL_NAME
# Kleinste maat van het venster: daaronder valt in Refine de kop rechts weg en schuift de video over de tijdlijn
# (gezien 25 november). Het standaardvenster (980 x 620) zit er net boven.
MIN_SIZE = (960, 600)
LOGDIR = Path.home() / "Library" / "Logs" / INTERNAL_NAME
PORT = 8765
BASE = f"http://localhost:{PORT}"


def prepare():
    """Mappen, zoekpad en log, voordat er iets anders geladen wordt."""
    SUPPORT.mkdir(parents=True, exist_ok=True)   # de verhuizing van "Iconik Transcribe" (vóór 0.2.0) is weg sinds stap 6g
    LOGDIR.mkdir(parents=True, exist_ok=True)
    os.environ["PATH"] = f"{RES / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin"
    os.chdir(SUPPORT)
    # Alles wat het proces schrijft, ook uit ffmpeg en C-bibliotheken, naar het log.
    log = open(LOGDIR / "serve.log", "a", buffering=1)
    os.dup2(log.fileno(), 1)
    os.dup2(log.fileno(), 2)


def clear_log():
    """Log wissen ("Verwijder ook van deze Mac"): het lopende log leeg en het vorige weg. Het proces schrijft in
    toevoegmodus, dus het schrijft daarna gewoon vooraan verder."""
    try:
        os.truncate(LOGDIR / "serve.log", 0)
        (LOGDIR / "serve.log.1").unlink(missing_ok=True)
        print(f"[{datetime.now():%H:%M:%S}] log gewist op verzoek")
        return True
    except OSError as error:
        print(f"Log wissen mislukte: {error}")
        return False


def reopen_log():
    log = open(LOGDIR / "serve.log", "a", buffering=1)
    os.dup2(log.fileno(), 1)
    os.dup2(log.fileno(), 2)


def keep_log():
    """Elk uur kijken of het log te groot of te oud is (serve.rotate_log), niet alleen bij het starten: de app
    draait soms weken achter elkaar."""
    while True:
        time.sleep(3600)
        if serve.rotate_log(LOGDIR / "serve.log"):
            reopen_log()
            print(f"===== log begonnen {datetime.now():%Y-%m-%d %H:%M:%S} =====")


def log_start():
    """Kopregel in het log. Pas als vaststaat dat dit exemplaar de app wordt: een tweede start (een klik
    in Iconik terwijl de app al draait) schreef hem anders midden in de regels van een lopende opdracht."""
    if serve.rotate_log(LOGDIR / "serve.log"):   # te groot of te oud: het oude is nu serve.log.1
        reopen_log()
    threading.Thread(target=keep_log, name="log", daemon=True).start()
    code = f"code-update {CODE_VERSION}" if CODE_VERSION else "code uit de bundel"
    cache = "MallocLargeCache=" + os.environ.get("MallocLargeCache", "standaard")   # uit LSEnvironment in Info.plist
    print(f"\n===== app gestart {datetime.now():%Y-%m-%d %H:%M:%S} vanaf {RES.parent.parent} ({code}, {cache}) =====")


prepare()
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transcribe  # noqa: E402  (na prepare, zodat het zoekpad en de telemetrie-instelling kloppen)
import serve  # noqa: E402

window = None
hidden = False  # het venster is verborgen (rode knop of Cmd+W)


def show(page=None):
    """Venster tonen en naar voren halen, eventueel met een andere pagina."""
    global hidden
    if window is None:
        return
    if page:
        window.load_url(BASE + serve.window_url(page))   # langs /window/open: zeker met de cookie
    hidden = False
    window.show()
    reconcile()


settings_window = None
settings_lock = threading.Lock()   # twee snelle klikken mogen geen twee vensters geven


def open_settings(tab=None):
    """Het venster Instellingen tonen, altijd één exemplaar, eventueel op een tab. Mag vanaf elke draad.
    pywebview maakt een venster na de start alleen meteen aan vanaf een andere draad dan de hoofddraad."""
    global settings_window
    if threading.current_thread() is threading.main_thread():
        threading.Thread(target=open_settings, args=(tab,), daemon=True).start()
        return
    import webview
    from PyObjCTools import AppHelper
    import AppKit
    page = "/settings-window" + (f"?tab={tab}" if tab else "")
    with settings_lock:
        if settings_window is None:
            settings_window = webview.create_window(
                transcribe.L("Instellingen", "Settings"), BASE + serve.window_url(page),
                width=820, height=600, min_size=(640, 400))
            settings_window.events.closing += on_settings_closing
        else:
            if tab:
                settings_window.load_url(BASE + serve.window_url(page))
            settings_window.show()
    # Staat de app alleen in de menubalk, dan komt een venster pas naar voren als de app actief wordt.
    AppHelper.callAfter(AppKit.NSApp.activateIgnoringOtherApps_, True)


def on_settings_closing():
    """Rode knop of Cmd+W in Instellingen: verbergen, zodat het venster en de tab de volgende keer meteen terug zijn."""
    if settings_window is not None:
        settings_window.hide()
    return False


def settings_title(title):
    """De titel van het venster Instellingen volgt de tab (gevraagd door de pagina via /window/title)."""
    if settings_window is not None:
        settings_window.set_title(title)


def choose_save_path(folder, name):
    """Het bewaarvenster van macOS, voor de export uit Refine. Geeft het gekozen pad of None (geannuleerd).
    Wordt aangeroepen vanuit een draad van de ontvanger; pywebview toont het venster op de hoofddraad."""
    if window is None:
        return None
    import webview
    kind = getattr(getattr(webview, "FileDialog", None), "SAVE", None) or getattr(webview, "SAVE_DIALOG", None)
    try:
        chosen = window.create_file_dialog(kind, directory=folder or "", save_filename=name)
    except Exception as error:
        print(f"Bewaarvenster lukte niet: {type(error).__name__}: {error}")
        return None
    if chosen and not isinstance(chosen, str):
        chosen = chosen[0]
    return str(chosen) if chosen else None


def choose_subtitle_file(folder):
    """Laat iemand een .srt- of .vtt-bestand kiezen om in Refine in te laden. Geeft het pad of None."""
    if window is None:
        return None
    import webview
    kind = getattr(getattr(webview, "FileDialog", None), "OPEN", None) or getattr(webview, "OPEN_DIALOG", None)
    chosen = None
    for types in (("Subtitles (*.srt;*.vtt)",), ()):     # lukt het filter niet in deze versie, dan zonder
        try:
            chosen = window.create_file_dialog(kind, directory=folder or "", allow_multiple=False, file_types=types)
            break
        except Exception as error:
            print(f"Bestand kiezen lukte niet: {type(error).__name__}: {error}")
    if chosen and not isinstance(chosen, str):
        chosen = chosen[0]
    return str(chosen) if chosen else None


def choose_media_files():
    """Kies bestanden… in de opdrachtenlijst: het openvenster van macOS, meerdere tegelijk. Geeft een lijst paden."""
    if window is None:
        return []
    import webview
    kind = getattr(getattr(webview, "FileDialog", None), "OPEN", None) or getattr(webview, "OPEN_DIALOG", None)
    pattern = ";".join("*" + ext for ext in sorted(transcribe.MEDIA_EXTENSIONS))
    chosen = None
    for types in ((transcribe.L("Video en audio", "Video and audio") + f" ({pattern})",), ()):   # zonder filter als het niet lukt
        try:
            chosen = window.create_file_dialog(kind, allow_multiple=True, file_types=types)
            break
        except Exception as error:
            print(f"Bestanden kiezen lukte niet: {type(error).__name__}: {error}")
    if not chosen:
        return []
    return [str(c) for c in ([chosen] if isinstance(chosen, str) else chosen)]


def choose_folder(prompt, start=None):
    """Een map kiezen met het open-venster van macOS, in deze app (geen osascript: dat kost seconden). Met de vraag
    bovenin, zodat duidelijk is waarvoor. Wordt aangeroepen vanuit een draad van de ontvanger; het venster draait op de
    hoofddraad. Geeft het pad of None."""
    import AppKit
    from PyObjCTools import AppHelper
    done, box = threading.Event(), []

    def run():
        try:
            panel = AppKit.NSOpenPanel.openPanel()
            panel.setCanChooseDirectories_(True)
            panel.setCanChooseFiles_(False)
            panel.setAllowsMultipleSelection_(False)
            panel.setCanCreateDirectories_(True)
            panel.setMessage_(prompt)
            panel.setPrompt_(transcribe.L("Kies", "Choose"))
            if start and Path(start).is_dir():
                panel.setDirectoryURL_(AppKit.NSURL.fileURLWithPath_(str(start)))
            AppKit.NSApp.activateIgnoringOtherApps_(True)
            if panel.runModal() == AppKit.NSModalResponseOK and panel.URL() is not None:
                box.append(str(panel.URL().path()))
        except Exception as error:
            print(f"Map kiezen lukte niet: {type(error).__name__}: {error}")
        finally:
            done.set()
    AppHelper.callAfter(run)
    done.wait()
    return box[0] if box else None


def on_drop(event):
    """Bestanden of mappen losgelaten op de opdrachtenlijst. pywebview zet het echte pad bij elk bestand
    (pywebviewFullPath); het venster zelf ziet alleen namen."""
    files = (((event or {}).get("dataTransfer") or {}).get("files")) or []
    paths = [f.get("pywebviewFullPath") for f in files if isinstance(f, dict) and f.get("pywebviewFullPath")]
    print(f"[{datetime.now():%H:%M:%S}] losgelaten op de lijst: {len(files)}, met pad: {len(paths)}")
    if paths:
        threading.Thread(target=serve.add_local, args=(paths,), daemon=True, name="toevoegen").start()


def listen_for_drops():
    """Elke keer dat de opdrachtenlijst laadt: naar het loslaten luisteren. Alleen daar, niet in Refine of
    Instellingen. Niet stop_propagation: het venster haalt bij het loslaten zelf de blauwe zone weg."""
    from urllib.parse import urlparse
    from webview.dom import DOMEventHandler
    try:
        if urlparse(window.get_current_url() or "").path != "/":
            return
        window.dom.document.events.drop += DOMEventHandler(on_drop, prevent_default=True, stop_propagation=False)
    except Exception as error:
        print(f"Slepen op de lijst lukte niet: {type(error).__name__}: {error}")


def local_get(path, timeout=60):
    """GET op de eigen ontvanger, zonder doorverwijzingen te volgen. Geeft (status, Location)."""
    connection = http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
    headers = {"X-Local-Transcribe": "1"}  # /window/show vraagt erom
    try:
        headers[serve.KEY_HEADER] = serve.listener_key()   # de sessie voor de app zelf en een tweede start
    except Exception:
        pass
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        location = response.getheader("Location") or ""
        response.read()
        return response.status, location
    finally:
        connection.close()


def refine_page(url):
    """De knop Refine transcript in Iconik; de pagina zelf bepaalt serve.refine_link (getest)."""
    page = serve.refine_link(url)
    if page:
        print(f"[{datetime.now():%H:%M:%S}] Refine uit Iconik: {page}")
    return page


def send_link(url):
    """Geeft een link uit Iconik aan de ontvanger. Geeft de pagina terug die het venster moet tonen."""
    if url.startswith("iconiktranscribe://refine"):
        return refine_page(url)
    query = url.split("?", 1)[1] if "?" in url else ""
    if not query:
        return None
    try:
        _, location = local_get(f"/transcribe/{serve.listener_key()}?{query}")
        print(f"[{datetime.now():%H:%M:%S}] link uit Iconik, doorverwezen naar: {location or 'niets'}")
        return "/login" if location.endswith("/login") else "/"
    except Exception as error:
        print(f"Link uit Iconik verwerken mislukte: {type(error).__name__}: {error}")
        return None


def on_link(url):
    """Een klik op Local Transcribe in Iconik. Draait in een eigen draad."""
    show(send_link(url))


def our_receiver_running():
    """Draait er al een exemplaar van deze app op de poort?"""
    try:
        status, _ = local_get("/window/state", timeout=2)
        return status == 200
    except Exception:
        return False


def run_as_messenger():
    """Er draait al een exemplaar (bijvoorbeeld vanaf een andere kopie van de app).

    Dan geven we een eventuele link door, laten het venster daar naar voren komen
    en stoppen we zelf, zonder Dock-icoon en zonder melding.
    """
    import objc
    import AppKit
    from PyObjCTools import AppHelper

    print(f"[{datetime.now():%H:%M:%S}] tweede start: doorgegeven aan de app die al draait")
    handled = {"link": False}

    def forward(urls):
        page = None
        for url in urls:
            page = send_link(url) or page
        try:
            from urllib.parse import quote
            local_get(f"/window/show?page={quote(page or '/', safe='')}", timeout=5)
        except Exception:
            pass
        AppHelper.callAfter(AppKit.NSApp.terminate_, None)

    class LocalTranscribeMessenger(AppKit.NSObject):
        @objc.typedSelector(b"v@:@@")
        def application_openURLs_(self, app, urls):
            handled["link"] = True
            threading.Thread(target=forward, args=([str(u.absoluteString()) for u in urls],), daemon=True).start()

        def applicationDidFinishLaunching_(self, notification):
            # Komt er binnen een seconde geen link, dan was het een gewone start: venster tonen.
            def later():
                if not handled["link"]:
                    threading.Thread(target=forward, args=([],), daemon=True).start()
            AppHelper.callLater(1.0, later)

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyProhibited)
    delegate = LocalTranscribeMessenger.alloc().init()
    app.setDelegate_(delegate)
    AppHelper.runEventLoop()


def restart():
    """Na een code-update: deze app afsluiten en opnieuw openen, zodat de nieuwe code draait."""
    import subprocess
    import AppKit
    from PyObjCTools import AppHelper
    bundle = RES.parent.parent
    if bundle.suffix != ".app":
        print("Herstarten kan alleen vanuit de app zelf.")
        return
    print(f"[{datetime.now():%H:%M:%S}] de app herstart (update of vastgelopen opdracht)")
    # Een los scriptje wacht tot dit proces weg is en opent dan de app. Is dit proces na een minuut nog
    # niet weg (iemand koos Annuleren), dan opent het niets.
    script = ("n=0; while kill -0 \"$1\" 2>/dev/null && [ $n -lt 120 ]; do sleep 0.5; n=$((n+1)); done; "
              "kill -0 \"$1\" 2>/dev/null || open \"$2\"")
    subprocess.Popen(["/bin/sh", "-c", script, "sh", str(os.getpid()), str(bundle)], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    AppHelper.callAfter(AppKit.NSApp.terminate_, None)


def on_closing():
    """Rode knop of Cmd+W: alleen verbergen, de app en het werk lopen door."""
    global hidden
    if window is not None:
        window.hide()
        hidden = True
        reconcile()
    return False


menubar = None  # (statusitem, doel), alleen zolang opdrachten op afstand aan staan


def status_text():
    import worker as remote
    if serve.quit_after.is_set():
        return transcribe.L("Sluit af na deze opdracht", "Quits after this job")
    if serve.busy():
        return transcribe.L("Bezig met een opdracht", "Working on a job")
    if remote.paused():
        until, why = remote.state["paused_until"], remote.state.get("pause_reason") or ""
        return transcribe.L(f"Gepauzeerd tot {until}" + (f": {why[:70]}" if why else ""),
                            f"Paused until {until}" + (f": {why[:70]}" if why else ""))
    return serve.auto_status_text() or transcribe.L("Wacht op opdrachten", "Waiting for jobs")


def reconcile():
    """Menubalkicoon en Dock-icoon in lijn brengen met de instellingen. Mag vanaf elke draad."""
    from PyObjCTools import AppHelper
    AppHelper.callAfter(apply_menubar)


# Het app-icoon (icon.svg) zonder achtergrond: geluidsbalkjes links, tekstregels rechts (x, y, breedte, hoogte).
GLYPH = [(222, 437, 44, 150), (290, 347, 44, 330), (358, 397, 44, 230), (426, 457, 44, 110),
         (522, 409, 104, 42), (642, 409, 160, 42), (522, 491, 150, 42), (688, 491, 58, 42), (762, 491, 40, 42),
         (522, 573, 84, 42), (622, 573, 112, 42)]


def glyph(height=16):
    """Menubalkicoon als sjabloonafbeelding: macOS kleurt het zelf voor licht en donker."""
    import AppKit
    import Foundation
    x0, y0, width, tall = 222, 347, 580, 330
    scale = height / tall

    def draw(rect):
        AppKit.NSColor.blackColor().set()
        for x, y, w, h in GLYPH:
            AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                Foundation.NSMakeRect((x - x0) * scale, (y - y0) * scale, w * scale, h * scale),
                min(w, h) * scale / 2, min(w, h) * scale / 2).fill()
        return True

    image = AppKit.NSImage.imageWithSize_flipped_drawingHandler_(Foundation.NSMakeSize(width * scale, height), True, draw)
    image.setTemplate_(True)
    return image


_Target = None


def menu_target():
    """De klasse voor de menu-acties. Een Objective-C klasse kan maar één keer bestaan, dus één keer aanmaken."""
    global _Target
    if _Target is None:
        import AppKit

        class MenuTarget(AppKit.NSObject):
            def openWindow_(self, sender):
                show()

            def openSettings_(self, sender):
                open_settings()

            def quitApp_(self, sender):
                AppKit.NSApp.terminate_(None)

            def resumeNow_(self, sender):
                import worker as remote
                remote.resume()
                remote.wake.set()

            def menuNeedsUpdate_(self, menu):
                import worker as remote
                menu.itemAtIndex_(0).setTitle_(status_text())
                menu.itemAtIndex_(2).setHidden_(not remote.paused())   # "Nu hervatten" alleen tijdens een pauze

        _Target = MenuTarget
    return _Target


def apply_menubar():
    """Op de hoofddraad: icoon in de menubalk zolang opdrachten op afstand aan staan, Dock-icoon weg als het venster verborgen is."""
    global menubar
    import AppKit
    want = serve.worker_enabled()
    if want and menubar is None:
        target = menu_target().alloc().init()
        menu = AppKit.NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)
        menu.addItemWithTitle_action_keyEquivalent_(status_text(), None, "").setEnabled_(False)
        menu.addItem_(AppKit.NSMenuItem.separatorItem())
        for title, action in ((transcribe.L("Nu hervatten", "Resume now"), b"resumeNow:"),
                              (transcribe.L("Venster openen", "Open window"), b"openWindow:"),
                              (transcribe.L("Instellingen…", "Settings…"), b"openSettings:"),
                              (transcribe.L("Stop", "Quit"), b"quitApp:")):
            item = menu.addItemWithTitle_action_keyEquivalent_(title, action, "")
            item.setTarget_(target)
        menu.setDelegate_(target)
        item = AppKit.NSStatusBar.systemStatusBar().statusItemWithLength_(AppKit.NSVariableStatusItemLength)
        item.button().setImage_(glyph())
        item.setMenu_(menu)
        item.setVisible_(True)
        menubar = (item, target, menu)
        print(f"[{datetime.now():%H:%M:%S}] menubalk: icoon geplaatst")
        from PyObjCTools import AppHelper
        AppHelper.callLater(3, report_menubar)
    elif not want and menubar is not None:
        AppKit.NSStatusBar.systemStatusBar().removeStatusItem_(menubar[0])
        menubar = None
        print(f"[{datetime.now():%H:%M:%S}] menubalk: icoon weggehaald")
    policy = AppKit.NSApplicationActivationPolicyAccessory if (want and hidden) else AppKit.NSApplicationActivationPolicyRegular
    app = AppKit.NSApp
    if app.activationPolicy() != policy:
        app.setActivationPolicy_(policy)
        if policy == AppKit.NSApplicationActivationPolicyRegular and not hidden:
            app.activateIgnoringOtherApps_(True)


def note_storage_seen():
    """Op de hoofddraad. Staat het venster voor terwijl er opslag weg is, dan heeft de gebruiker de gele
    balk gezien: de melding bij de bevestigende controle kan dan weg, ook als de app intussen naar de
    achtergrond ging. Meestal werp je een schijf uit in de Finder, dus op het moment zelf staat de app
    niet voor; daarom elke paar seconden kijken in plaats van alleen bij het wegvallen."""
    import AppKit
    offline = serve.storage.get("offline") or []
    if not offline:
        return
    app = AppKit.NSApp
    if app.isActive() and not hidden and window is not None and not app.isHidden():
        storage_alert["seen"].update(serve.storage_labels(offline))


menubar_tries = [0]


def report_menubar():
    """Op de hoofddraad, kort na het plaatsen: staat het icoon echt in de menubalk? Voor het log."""
    global menubar
    if menubar is None:
        return
    item = menubar[0]
    window = item.button().window()
    frame = window.frame() if window is not None else None
    screen = window.screen() if window is not None else None
    where = (f"x={frame.origin.x:.0f} y={frame.origin.y:.0f} breedte={frame.size.width:.0f}" if frame is not None else "geen venster")
    print(f"[{datetime.now():%H:%M:%S}] menubalk: zichtbaar={item.isVisible()} {where} scherm={'ja' if screen is not None else 'nee'}"
          f" venster zichtbaar={window.isVisible() if window is not None else '-'}")
    # Een icoon dat echt in de menubalk staat, heeft een venster bovenaan het scherm. Op (0, 0) heeft macOS hem
    # niet geplaatst (gezien op macOS 26 bij het opstarten van de app): weghalen en opnieuw aanmaken.
    placed = frame is not None and screen is not None and frame.origin.y > 0
    if not placed and menubar_tries[0] < 5:
        import AppKit
        menubar_tries[0] += 1
        AppKit.NSStatusBar.systemStatusBar().removeStatusItem_(item)
        menubar = None
        print(f"[{datetime.now():%H:%M:%S}] menubalk: niet geplaatst, poging {menubar_tries[0] + 1}")
        apply_menubar()


def watch_settings():
    """Het vinkje in Voorkeuren kan elk moment veranderen: elke paar seconden bijwerken."""
    import time
    from PyObjCTools import AppHelper
    while True:
        time.sleep(3)
        try:
            reconcile()
            AppHelper.callAfter(note_storage_seen)
        except Exception as error:
            print(f"menubalk: {error}")


storage_alert = {"open": False, "seen": set()}   # "seen": opslag waarvan de gele balk al in beeld was


def on_storage(kind, names):
    """Van de bewaking in serve.py, vanaf elke draad."""
    from PyObjCTools import AppHelper
    AppHelper.callAfter(show_storage_warning, kind, names)


def show_storage_warning(kind, names):
    """Op de hoofddraad. Een uitroepteken op het Dock-icoon zolang er opslag weg is, en een melding als
    hij wegvalt of bij opstarten niet bereikbaar is, maar alleen als het venster niet voor in beeld staat:
    dan toont de gele balk het al. Er staat nooit meer dan een melding tegelijk open."""
    import AppKit
    app = AppKit.NSApp
    in_front = app.isActive() and not hidden and window is not None and not app.isHidden()
    if kind == "gone":
        # Net weg, de melding volgt pas bij de volgende controle. Staat het venster nu voor, dan heeft de
        # gebruiker de balk gezien, ook als hij de app daarna naar de achtergrond haalt.
        if in_front:
            storage_alert["seen"].update(names)
        return
    tile = app.dockTile()
    if kind == "back":
        storage_alert["seen"].clear()
        if not serve.storage["warned"]:
            tile.setBadgeLabel_(None)
        return
    tile.setBadgeLabel_("!")
    if storage_alert["open"]:
        return
    if in_front or set(names) <= storage_alert["seen"]:
        return   # de gele balk was of is in beeld: een melding erbovenop is dubbel
    which = ", ".join(names)
    alert = AppKit.NSAlert.alloc().init()
    alert.setMessageText_(transcribe.L("Opslag (ISG) niet bereikbaar", "Storage (ISG) not reachable") if kind == "startup"
                          else transcribe.L("Verbinding met de opslag (ISG) verbroken", "Connection to the storage (ISG) lost"))
    alert.setInformativeText_(transcribe.L(
        f"{which}\n\nAutomatisch transcriberen pakt van deze opslag niets op tot hij weer gekoppeld is. "
        "Koppel de opslag opnieuw, bijvoorbeeld in de Finder; de app gaat daarna vanzelf verder.",
        f"{which}\n\nAutomatic transcription picks up nothing from this storage until it is connected again. "
        "Connect the storage again, for example in the Finder; the app then carries on by itself."))
    alert.addButtonWithTitle_("OK")
    alert.setAlertStyle_(AppKit.NSAlertStyleWarning)
    AppKit.NSApp.activateIgnoringOtherApps_(True)   # ook als alleen het menubalkicoon er is
    storage_alert["open"] = True
    try:
        alert.runModal()
    finally:
        storage_alert["open"] = False


STARTING = SUPPORT / "code" / "starting"


def begin_start():
    """Een code-update die niet tot een venster komt, wordt bij de volgende start overgeslagen (zie main.py)."""
    if CODE_VERSION:
        STARTING.parent.mkdir(parents=True, exist_ok=True)
        STARTING.write_text(f"{CODE_VERSION} {os.getpid()}")


def about_versions(code, bundle):
    """De opties voor het About-venster van macOS: "Version 0.3.6 (bundle 0.3.4)" na een code-update,
    gewoon "Version 0.3.6" als code en bundel gelijk zijn. Een lege "Version" laat de haakjes weg;
    dezelfde versie gaf "Version 0.3.6 (0.3.6)"."""
    return {"ApplicationVersion": code, "Version": "" if not bundle or bundle == code else f"bundle {bundle}"}


_about = []  # het doel van het menu-item, zodat Python het niet opruimt


def fix_app_menu():
    """Op de hoofddraad. macOS haalt de versie in About uit Info.plist, en een code-update raakt de bundel
    nooit: na een update stond er dan de versie van de bundel. Het item krijgt een eigen doel.
    Onder About komt Instellingen… met Cmd+komma, zoals in elke Mac-app."""
    import objc
    import AppKit

    class AboutTarget(AppKit.NSObject):
        @objc.typedSelector(b"v@:@")
        def showAbout_(self, sender):
            bundle = AppKit.NSBundle.mainBundle().infoDictionary().get("CFBundleShortVersionString")
            AppKit.NSApp.activateIgnoringOtherApps_(True)
            AppKit.NSApp.orderFrontStandardAboutPanelWithOptions_(about_versions(transcribe.APP_VERSION, bundle and str(bundle)))

        @objc.typedSelector(b"v@:@")
        def openSettings_(self, sender):
            open_settings()

    try:
        menu = AppKit.NSApp.mainMenu()
        app_menu = menu.itemAtIndex_(0).submenu() if menu and menu.numberOfItems() else None
        for item in (app_menu.itemArray() if app_menu else []):
            if item.action() == "orderFrontStandardAboutPanel:":
                target = AboutTarget.alloc().init()
                _about.append(target)
                item.setTarget_(target)
                item.setAction_("showAbout:")
                place = app_menu.indexOfItem_(item) + 1
                settings_item = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                    transcribe.L("Instellingen…", "Settings…"), "openSettings:", ",")
                settings_item.setTarget_(target)
                app_menu.insertItem_atIndex_(AppKit.NSMenuItem.separatorItem(), place)
                app_menu.insertItem_atIndex_(settings_item, place + 1)
                return
        print("About: menu-item niet gevonden")
    except Exception as error:
        print(f"About: {error}")


_find = []  # het doel van de menu-items voor zoeken, zodat Python het niet opruimt


def find_in_window(js):
    """Een zoekactie naar Refine. Alleen de pagina van Refine kent de functies; elders gebeurt er niets.
    In een eigen draad: evaluate_js wacht op de hoofddraad, en daar komt het menu vandaan."""
    import webview
    script = f"typeof {js.split('(')[0]} === 'function' && {js}"
    for w in list(webview.windows):
        threading.Thread(target=w.evaluate_js, args=(script,), daemon=True).start()


def add_find_menu():
    """Op de hoofddraad. Wijzig › Zoek met Zoek…, Zoek en vervang…, Volgende en Vorige, zoals in elke Mac-app, zodat zoeken in
    Refine ook te vinden is zonder de sneltoets te kennen. Het menu vangt ⌘F, ⌥⌘F en ⌘G voor de pagina ze ziet."""
    import objc
    import AppKit

    class FindTarget(AppKit.NSObject):
        @objc.typedSelector(b"v@:@")
        def findOpen_(self, sender):
            find_in_window("openFind()")

        @objc.typedSelector(b"v@:@")
        def findReplace_(self, sender):
            find_in_window("openFind(true)")

        @objc.typedSelector(b"v@:@")
        def findNext_(self, sender):
            find_in_window("findStep(1)")

        @objc.typedSelector(b"v@:@")
        def findPrevious_(self, sender):
            find_in_window("findStep(-1)")

    try:
        menu = AppKit.NSApp.mainMenu()
        edit = None
        for top in (menu.itemArray() if menu else []):
            sub = top.submenu()
            if sub and any(item.action() in ("copy:", "selectAll:") for item in sub.itemArray()):
                edit = sub
                break
        if edit is None:
            print("Zoeken: Wijzig-menu niet gevonden")
            return
        target = FindTarget.alloc().init()
        _find.append(target)
        L = transcribe.L
        find_menu = AppKit.NSMenu.alloc().initWithTitle_(L("Zoek", "Find"))
        for title, action, key, mods in ((L("Zoek…", "Find…"), "findOpen:", "f", 0),
                                         (L("Zoek en vervang…", "Find and Replace…"), "findReplace:", "f", AppKit.NSEventModifierFlagOption),
                                         (L("Volgende", "Find Next"), "findNext:", "g", 0),
                                         (L("Vorige", "Find Previous"), "findPrevious:", "g", AppKit.NSEventModifierFlagShift)):
            item = find_menu.addItemWithTitle_action_keyEquivalent_(title, action, key)
            item.setKeyEquivalentModifierMask_(AppKit.NSEventModifierFlagCommand | mods)
            item.setTarget_(target)
        holder = AppKit.NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(L("Zoek", "Find"), None, "")
        holder.setSubmenu_(find_menu)
        edit.addItem_(AppKit.NSMenuItem.separatorItem())
        edit.addItem_(holder)
    except Exception as error:
        print(f"Zoeken: {error}")


OLD_BUNDLE = "Local Transcribe for Iconik.app"   # de naam van de bundel tot stap 6g
OLD_BUNDLE_KEPT = SUPPORT / "old-app-kept"       # iemand zei Laat staan: niet elke start opnieuw vragen


def offer_old_bundle():
    """Na de nieuwe naam (stap 6g) staat de oude app nog naast de nieuwe (in Programma's na het slepen uit de dmg).
    Eén keer vragen of hij naar de prullenmand mag; instellingen en inlog staan los van de app en blijven."""
    here = serve.bundle_path()
    if here is None:
        return
    old = here.with_name(OLD_BUNDLE)
    if old == here or not old.is_dir() or OLD_BUNDLE_KEPT.exists():
        return
    import AppKit
    alert = AppKit.NSAlert.alloc().init()
    alert.setMessageText_(transcribe.L("De oude versie staat er nog", "The old version is still there"))
    alert.setInformativeText_(transcribe.L(
        f"{OLD_BUNDLE} staat nog in {old.parent.name}. De app heet nu {transcribe.DISPLAY_NAME}. De oude versie naar de "
        "prullenmand? Je instellingen, je inlog en je transcripten blijven: die staan los van de app.",
        f"{OLD_BUNDLE} is still in {old.parent.name}. The app is now called {transcribe.DISPLAY_NAME}. Move the old "
        "version to the Trash? Your settings, your login and your transcripts stay: they are kept apart from the app."))
    alert.addButtonWithTitle_(transcribe.L("Naar de prullenmand", "Move to Trash"))
    alert.addButtonWithTitle_(transcribe.L("Laat staan", "Keep it"))
    AppKit.NSApp.activateIgnoringOtherApps_(True)
    if alert.runModal() != AppKit.NSAlertFirstButtonReturn:
        OLD_BUNDLE_KEPT.touch()
        print("Oude app: blijft staan op verzoek.")
        return
    reason = serve.system.trash(old)
    print(f"Oude app naar de prullenmand: {'gelukt' if not reason else reason}")
    if reason:
        alert = AppKit.NSAlert.alloc().init()
        alert.setMessageText_(transcribe.L("Dat lukte niet", "That did not work"))
        alert.setInformativeText_(transcribe.L(f"Sleep {OLD_BUNDLE} zelf naar de prullenmand.",
                                               f"Drag {OLD_BUNDLE} to the Trash yourself."))
        alert.runModal()


def mark_started():
    global hidden
    try:
        from PyObjCTools import AppHelper
        AppHelper.callAfter(fix_app_menu)
        AppHelper.callAfter(add_find_menu)
    except Exception as error:
        print(f"About: {error}")
    try:
        STARTING.unlink()
    except FileNotFoundError:
        pass
    serve.storage_hook = on_storage   # pas nu: het venster en de hoofdlus zijn er
    while serve.storage_pending:
        on_storage(*serve.storage_pending.pop(0))
    if serve.login_item_on():   # het pad naar de app bijwerken: na de nieuwe naam (stap 6g) wees het naar de oude bundel
        serve.set_login_item(True)
    try:
        from PyObjCTools import AppHelper
        AppHelper.callAfter(offer_old_bundle)
    except Exception as error:
        print(f"Oude app: {error}")
    if serve.LOGIN_MARKER.exists():  # gestart door inloggen: met opdrachten op afstand aan meteen naar de menubalk
        serve.LOGIN_MARKER.unlink(missing_ok=True)
        if serve.worker_enabled() and window is not None:
            hidden = True
            window.hide()
            reconcile()


MENU_NL = {   # het app-menu bovenin maakt pywebview, standaard alleen in het Engels; woorden zoals macOS ze gebruikt
    "global.quitConfirmation": "Weet je zeker dat je wilt stoppen?", "global.ok": "OK", "global.quit": "Stop",
    "global.cancel": "Annuleer", "global.saveFile": "Bewaar bestand",
    "cocoa.menu.about": "Over", "cocoa.menu.services": "Voorzieningen", "cocoa.menu.view": "Weergave",
    "cocoa.menu.edit": "Wijzig", "cocoa.menu.hide": "Verberg", "cocoa.menu.hideOthers": "Verberg andere",
    "cocoa.menu.showAll": "Toon alles", "cocoa.menu.quit": "Stop",
    "cocoa.menu.fullscreen": "Activeer schermvullende weergave", "cocoa.menu.cut": "Knip",
    "cocoa.menu.copy": "Kopieer", "cocoa.menu.paste": "Plak", "cocoa.menu.selectAll": "Selecteer alles",
}


def menu_texts():
    """Teksten voor het app-menu in de taal van de app (bij de start; na een taalwissel bij de volgende)."""
    return MENU_NL if transcribe.app_language() == "nl" else {}


# Rechtsklikmenu in een bewerkveld: deze onderdelen van WebKit blijven weg, de rest (spelling, Writing Tools,
# knippen en plakken, opzoeken) blijft staan. Buiten een bewerkveld blijft het menu leeg zoals pywebview het doet.
EDIT_MENU_MARKERS = {"WKMenuItemIdentifierCut", "WKMenuItemIdentifierPaste", "WKMenuItemIdentifierSpellingMenu"}
EDIT_MENU_HIDDEN = {"WKMenuItemIdentifierReload", "WKMenuItemIdentifierGoBack", "WKMenuItemIdentifierGoForward",
                    "WKMenuItemIdentifierInspectElement", "WKMenuItemIdentifierOpenLinkInNewWindow",
                    "WKMenuItemIdentifierDownloadLinkedFile", "WKMenuItemIdentifierOpenFrameInNewWindow"}
# Submenu's zonder eigen ID, herkend aan de vaste tags van hun onderdelen (WebCore ContextMenuAction):
# lettertype (41-47) en schrijfrichting van alinea en selectie (52-54, 59-61). Zinloos in platte tekst.
EDIT_SUBMENU_HIDDEN_TAGS = set(range(41, 48)) | {52, 53, 54, 59, 60, 61}
_menu_logged = set()   # elke soort menu één keer in het log, om de onderdelen te kunnen nakijken


def text_tools(objc, AppKit, BrowserView):
    """Spelling en Writing Tools (Proeflezen, Herschrijven) in de bewerkvelden van Refine."""
    # WebKit leest dit bij de start; zonder waarde staat spelling tijdens het typen uit. Een eigen keuze van de
    # gebruiker (via Spelling en grammatica in het rechtsklikmenu) blijft voorgaan.
    AppKit.NSUserDefaults.standardUserDefaults().registerDefaults_({"WebContinuousSpellCheckingEnabled": True})
    Host = BrowserView.WebKitHost

    @objc.typedSelector(b"@@:{CGRect={CGPoint=dd}{CGSize=dd}}@")
    def initWithFrame_configuration_(self, frame, config):
        # Een WKWebView krijgt standaard de beperkte Writing Tools (alleen een paneel); "complete" geeft ook
        # proeflezen en herschrijven in de tekst zelf. Bestaat vanaf macOS 15.
        if config.respondsToSelector_(b"setWritingToolsBehavior:"):
            config.setWritingToolsBehavior_(1)   # NSWritingToolsBehaviorComplete
        return objc.super(Host, self).initWithFrame_configuration_(frame, config)

    @objc.typedSelector(b"v@:@@")
    def willOpenMenu_withEvent_(self, menu, event):
        ids = [str(item.identifier() or "") for item in menu.itemArray()]
        if tuple(ids) not in _menu_logged:
            _menu_logged.add(tuple(ids))
            def describe(item):
                if item.isSeparatorItem():
                    return "-"
                text = f"{item.identifier() or ''}#{item.tag()} {item.title()}"
                if item.submenu() is not None and not item.identifier():
                    text += " [" + ", ".join(f"#{sub.tag()}" for sub in item.submenu().itemArray()) + "]"
                return text
            parts = [describe(item) for item in menu.itemArray()]
            print(f"[{datetime.now():%H:%M:%S}] rechtsklikmenu: {' | '.join(parts)}")
        if not EDIT_MENU_MARKERS.intersection(ids):
            menu.removeAllItems()   # geen bewerkveld: zoals pywebview het doet
            return
        for item in list(menu.itemArray()):
            sub = item.submenu()
            if (str(item.identifier() or "") in EDIT_MENU_HIDDEN or
                    (sub is not None and EDIT_SUBMENU_HIDDEN_TAGS.intersection(i.tag() for i in sub.itemArray()))):
                menu.removeItem_(item)

    objc.classAddMethods(Host, [initWithFrame_configuration_, willOpenMenu_withEvent_])


def main():
    global window
    if our_receiver_running():
        run_as_messenger()
        return
    log_start()
    begin_start()
    try:
        serve.start(idle_exit=False)
    except OSError as error:
        print(f"Poort {PORT} is bezet ({error}) door iets anders dan deze app.")
        mark_started()  # dit ligt niet aan de code
        import subprocess
        subprocess.run(["osascript", "-e",
                        f'display alert "{transcribe.DISPLAY_NAME}" message "' + transcribe.L(
                            "Er draait nog een andere ontvanger op poort 8765. Sluit die af of herstart de Mac.",
                            "Another receiver is already running on port 8765. Quit it or restart the Mac.") + '"'])
        sys.exit(1)

    import objc
    import AppKit
    import webview
    from webview.platforms.cocoa import BrowserView

    class LocalTranscribeDelegate(BrowserView.AppDelegate):
        """Delegate van pywebview, uitgebreid met links, het Dock-icoon en afsluiten."""

        def applicationShouldTerminate_(self, app):
            if not serve.busy() or (serve.quit_after.is_set() and serve.current[0] is None):
                return AppKit.NSTerminateNow   # niets bezig, of de opdracht na "Na deze opdracht" is klaar
            alert = AppKit.NSAlert.alloc().init()
            alert.setMessageText_(transcribe.L("Er loopt nog een opdracht", "A job is still running"))
            alert.setInformativeText_(transcribe.L(
                "Na deze opdracht: de app maakt de lopende opdracht af, pakt niets nieuws meer op en sluit dan "
                "zelf af. Toch afsluiten breekt de opdracht af; je kunt hem later opnieuw starten vanuit Iconik.",
                "After this job: the app finishes the running job, picks up nothing new and then quits by itself. "
                "Quit anyway stops the job; you can start it again from Iconik later."))
            alert.addButtonWithTitle_(transcribe.L("Na deze opdracht", "After this job"))
            alert.addButtonWithTitle_(transcribe.L("Annuleren", "Cancel"))
            alert.addButtonWithTitle_(transcribe.L("Toch afsluiten", "Quit anyway"))
            alert.setAlertStyle_(AppKit.NSAlertStyleWarning)
            serve.quit_asking.set()   # zolang de vraag openstaat niets nieuws oppakken
            try:
                answer = alert.runModal()
            finally:
                serve.quit_asking.clear()
            if answer == AppKit.NSAlertThirdButtonReturn:
                print(f"[{datetime.now():%H:%M:%S}] afgesloten tijdens een opdracht")
                return AppKit.NSTerminateNow
            if answer == AppKit.NSAlertFirstButtonReturn:
                serve.quit_after.set()
                if serve.current[0] is None:
                    # De opdracht werd klaar terwijl de vraag openstond: er is niets meer om op te wachten.
                    print(f"[{datetime.now():%H:%M:%S}] opdracht was al klaar, de app sluit af")
                    return AppKit.NSTerminateNow
                print(f"[{datetime.now():%H:%M:%S}] sluit af na de lopende opdracht")
                reconcile()
            return AppKit.NSTerminateCancel

        @objc.typedSelector(b"Z@:@Z")
        def applicationShouldHandleReopen_hasVisibleWindows_(self, app, visible):
            show()  # klik op het Dock-icoon of de app opnieuw geopend
            return True

        @objc.typedSelector(b"v@:@@")
        def application_openURLs_(self, app, urls):
            for url in urls:
                threading.Thread(target=on_link, args=(str(url.absoluteString()),), daemon=True).start()

    BrowserView.AppDelegate = LocalTranscribeDelegate
    text_tools(objc, AppKit, BrowserView)
    serve.show_hook = show  # een tweede exemplaar kan zo het venster naar voren halen
    serve.settings_hook = open_settings  # het venster Instellingen (menu, en later het tandwiel)
    serve.title_hook = settings_title  # de titel van Instellingen volgt de tab
    serve.clear_log_hook = clear_log  # "Log wissen" bij het verwijderen van een opdracht
    serve.restart_hook = restart  # na een code-update
    serve.save_hook = choose_save_path  # ondertitels bewaren uit Refine
    serve.open_hook = choose_subtitle_file  # ondertitels inladen in Refine
    serve.choose_files_hook = choose_media_files  # Kies bestanden… in de opdrachtenlijst
    serve.folder_hook = choose_folder  # Map volgen…, Kies een andere plek…, In één map…
    from PyObjCTools import AppHelper
    serve.quit_hook = lambda: AppHelper.callAfter(AppKit.NSApp.terminate_, None)   # "Na deze opdracht"

    storage = SUPPORT / "webview"
    storage.mkdir(parents=True, exist_ok=True)
    # Het venster meldt zich met de sessie van deze start en krijgt de cookie; daarna gaat het naar de app.
    window = webview.create_window(transcribe.DISPLAY_NAME, BASE + serve.window_url(), width=980, height=620, min_size=MIN_SIZE)
    window.events.closing += on_closing
    window.events.loaded += listen_for_drops   # slepen op de opdrachtenlijst geeft echte paden
    # Niet in privemodus: zo blijft de inlog bij Iconik in dit venster bewaard.
    threading.Thread(target=watch_settings, daemon=True).start()
    webview.start(mark_started, private_mode=False, storage_path=str(storage), localization=menu_texts())  # de functie draait zodra het venster er is


if __name__ == "__main__":
    main()
