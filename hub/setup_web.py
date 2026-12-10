"""Einrichtungsseite des Hubs:  http://<hub>:8080/setup

Nur aus dem Heimnetz erreichbar (direkte Verbindung – nicht über Tailscale/Caddy) und mit
Hub-Passwort geschützt. Beim allerersten Aufruf legt man Namen und Passwort fest und
verbindet das eigene iPhone per QR-Code als Besitzer.
"""
import asyncio
import html
import io
import ipaddress
import json
import os
import secrets
import subprocess
import time
import urllib.parse

import requests
from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

import hub_config
import people

SESSIONS = {}            # token → {"exp", "csrf"}
SESSION_TTL = 12 * 3600
LAST_INVITE = {}         # Sitzung → zuletzt erzeugter Einladungslink (für die QR-Anzeige)
FLASH = {}               # Sitzung → Meldung nach dem Speichern
CTX = {}

E = html.escape


# ====================================================================== Hilfen
def _direct_lan(request: Request) -> bool:
    """Direkt aus dem Heimnetz? Über Proxys (Tailscale Funnel, Caddy) kommt alles von 127.0.0.1 → abgelehnt."""
    host = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback and os.environ.get("HUB_TEST_LOOPBACK_SETUP") == "1":   # nur Test-Instanz auf dem Rechner
        return True
    return (ip.is_private or ip.is_link_local) and not ip.is_loopback


def _session(request: Request):
    tok = request.cookies.get("hub_session", "")
    s = SESSIONS.get(tok)
    if s and s["exp"] > time.time():
        return tok, s
    return None, None


def _hubctl_bytes(*args, timeout=120):
    """Wie _hubctl, aber liefert die Rohausgabe (für die Sicherungsdatei)."""
    try:
        r = subprocess.run(["sudo", "-n", "/usr/local/sbin/hubctl", *args], capture_output=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr.decode(errors="replace")
    except FileNotFoundError:
        return 127, b"", "hubctl fehlt (Hub mit dem Installationsskript einrichten)"
    except subprocess.TimeoutExpired:
        return 124, b"", "Zeitüberschreitung"


async def _restore_upload(request):
    """Hochgeladene Sicherung nach /tmp/hub-restore.tgz legen und einspielen."""
    f = await request.form()
    up = f.get("backup")
    if not up or not getattr(up, "filename", ""):
        return False, "Bitte eine Sicherungsdatei (.tgz) auswählen."
    data = await up.read()
    if len(data) > 200_000_000 or data[:2] != b"\x1f\x8b":
        return False, "Das ist keine Sicherung des Hubs (.tgz)."
    fd = os.open("/tmp/hub-restore.tgz", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    rc, out = _hubctl("restore", timeout=120)
    return rc == 0, out[-300:] or ("ok" if rc == 0 else "Fehler")


def _hubctl(*args, timeout=60):
    try:
        r = subprocess.run(["sudo", "-n", "/usr/local/sbin/hubctl", *args], capture_output=True, text=True,
                           timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except FileNotFoundError:
        return 127, "hubctl fehlt (Hub mit dem Installationsskript einrichten)"
    except subprocess.TimeoutExpired:
        return 124, "Zeitüberschreitung"


def _qr_svg(text):
    try:
        import segno
    except ImportError:
        return "<p class=muted>(QR-Code: Paket „segno“ fehlt – Link unten verwenden)</p>"
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=6, border=2, dark="#0a0b0d", light="#ffffff")
    return buf.getvalue().decode()


CSS = """
:root{--bg:#0a0b0d;--card:#15171b;--line:#23262c;--text:#f3f4f6;--muted:#a0a6b0;--sun:#f6b73c;--ok:#46d39a;--bad:#ff8a5b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 -apple-system,system-ui,sans-serif}
main{max-width:760px;margin:0 auto;padding:24px 16px 80px}h1{font-size:28px;margin:8px 0 4px}h2{font-size:18px;margin:0 0 10px}
.muted{color:var(--muted)}.card{background:var(--card);border-radius:18px;padding:18px;margin:14px 0}
label{display:block;margin:10px 0 4px;color:var(--muted);font-size:13px}
input,select{width:100%;padding:10px 12px;border-radius:10px;border:1px solid var(--line);background:#0f1114;color:var(--text);font-size:15px}
button,.btn{display:inline-block;margin-top:12px;padding:10px 16px;border-radius:12px;border:0;background:var(--sun);color:#111;font-weight:600;font-size:15px;cursor:pointer;text-decoration:none}
.btn2{background:var(--line);color:var(--text)}.danger{background:#3a1d17;color:var(--bad)}
.row{display:flex;gap:10px;flex-wrap:wrap}.row>*{flex:1;min-width:180px}
.ok{color:var(--ok)}.bad{color:var(--bad)}.pill{display:inline-block;padding:2px 10px;border-radius:99px;background:var(--line);font-size:12px}
nav{display:flex;gap:6px;flex-wrap:wrap;margin:14px 0}nav a{color:var(--muted);text-decoration:none;padding:6px 12px;border-radius:99px;background:var(--card);font-size:13px}
nav a.on{background:var(--sun);color:#111}table{width:100%;border-collapse:collapse}td{padding:8px 4px;border-top:1px solid var(--line)}
.qr svg{width:220px;height:220px;border-radius:12px}code{background:#0f1114;padding:2px 6px;border-radius:6px;word-break:break-all}
.flash{background:#13261d;color:var(--ok);padding:10px 14px;border-radius:12px}.flash.err{background:#2a1712;color:var(--bad)}
"""

TABS = [("start", "Übersicht"), ("haus", "Geräte"), ("energie", "Energie"), ("klima", "Klima"),
        ("geraete", "Hausgeräte"), ("fern", "Fernzugriff"), ("personen", "Personen"), ("system", "System")]


def _page(title, body, tab=None, csrf=""):
    nav = ""
    if tab:
        nav = "<nav>" + "".join(f'<a class="{"on" if t == tab else ""}" href="/setup/{t}">{n}</a>' for t, n in TABS) + "</nav>"
    import i18n
    return HTMLResponse(i18n.tr_html(f"""<!doctype html><html lang=de><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>{E(title)} · Hub</title><style>{CSS}</style>
<main><div class=muted>{E(hub_config.get('home_name') or '')} · Hub {E(CTX.get('version', ''))}</div><h1>{E(title)}</h1>{nav}{body}</main></html>"""))


def _form(action, inner, csrf, button="Speichern", enctype=""):
    enc = f' enctype="{enctype}"' if enctype else ""
    return f'<form method=post action="{action}?csrf={csrf}"{enc}>{inner}<button>{E(button)}</button></form>'


def _field(name, label, value="", kind="text", placeholder="", help_=""):
    h = f'<div class="muted" style="font-size:12px;margin-top:4px">{help_}</div>' if help_ else ""
    return f'<label>{E(label)}</label><input name="{name}" type="{kind}" value="{E(str(value or ""))}" placeholder="{E(placeholder)}">{h}'


def _lang_select():
    cur = hub_config.get("lang") or "de"
    opts = "".join(f'<option value="{v}" {"selected" if cur == v else ""}>{n}</option>' for v, n in (("de", "Deutsch"), ("pt-BR", "Português (Brasil)")))
    return f'<label>Sprache / Idioma</label><select name=lang>{opts}</select>'


def _flash(tok):
    msg = FLASH.pop(tok, None)
    if not msg:
        return ""
    ok, text = msg
    return f'<div class="flash {"" if ok else "err"}">{E(text)}</div>'


def _done(tok, tab, ok=True, text="Gespeichert."):
    FLASH[tok] = (ok, text)
    return RedirectResponse(f"/setup/{tab}", status_code=303)


# ====================================================================== Seiten
def attach(app, ctx):
    CTX.update(ctx)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if path.startswith("/setup"):
            if not _direct_lan(request):
                return HTMLResponse("<h3>Die Einrichtung geht nur im Heimnetz.</h3>", status_code=403)
            if path not in ("/setup/login", "/setup/welcome", "/setup/welcome/restore"):
                if not hub_config.get("setup_password_hash"):
                    return RedirectResponse("/setup/welcome", status_code=303)
                tok, s = _session(request)
                if not s:
                    return RedirectResponse("/setup/login", status_code=303)
                if request.method == "POST":
                    if request.query_params.get("csrf") != s["csrf"]:
                        return HTMLResponse("Sitzung abgelaufen – bitte Seite neu laden.", status_code=400)
                request.state.tok, request.state.csrf = tok, s["csrf"]
        return await call_next(request)

    def new_session():
        tok = secrets.token_urlsafe(24)
        SESSIONS[tok] = {"exp": time.time() + SESSION_TTL, "csrf": secrets.token_urlsafe(16)}
        r = RedirectResponse("/setup/start", status_code=303)
        r.set_cookie("hub_session", tok, max_age=SESSION_TTL, httponly=True, samesite="strict")
        return tok, r

    # ---------------------------------------------------------------- Erster Start & Anmeldung
    @app.get("/setup")
    def setup_root():
        return RedirectResponse("/setup/start", status_code=303)

    @app.get("/setup/welcome")
    def welcome():
        if hub_config.get("setup_password_hash"):
            return RedirectResponse("/setup/login", status_code=303)
        body = f"""<div class=card><p>Willkommen! In drei Minuten ist dein Hub eingerichtet.</p>
        <form method=post action="/setup/welcome">
        {_lang_select()}
        {_field('home_name', 'Name deines Zuhauses', 'Mein Zuhause', placeholder='z. B. Haus am See')}
        {_field('pw', 'Hub-Passwort (für diese Einrichtungsseite)', '', 'password', help_='Mindestens 8 Zeichen. Die App braucht es nicht.')}
        {_field('pw2', 'Passwort wiederholen', '', 'password')}
        <button>Los geht’s</button></form></div>
        <div class=card><h2>Neuer Pi? Sicherung einspielen</h2>
        <p class=muted>Hast du eine Sicherung deines alten Hubs (.tgz)? Dann ist alles wieder da – Geräte, Personen, Szenen, Anmeldungen.</p>
        <form method=post action="/setup/welcome/restore" enctype="multipart/form-data">
        <input type=file name=backup accept=".tgz,.gz,application/gzip"><button class=btn2>Sicherung einspielen</button></form></div>"""
        return _page("Hub einrichten", body)

    @app.post("/setup/welcome/restore")
    async def welcome_restore(request: Request):
        if hub_config.get("setup_password_hash"):          # nur beim allerersten Start ohne Anmeldung
            return RedirectResponse("/setup/login", status_code=303)
        ok, msg = await _restore_upload(request)
        if not ok:
            return _page("Hub einrichten", f'<div class="flash err">{E(msg)}</div><a class=btn href="/setup/welcome">Zurück</a>')
        return _page("Sicherung eingespielt", '<div class="flash ok">Sicherung eingespielt – der Hub startet neu.</div>'
                     '<p>In etwa 20 Sekunden mit deinem bisherigen Hub-Passwort <a class=btn href="/setup/login">anmelden</a>.</p>')

    @app.post("/setup/welcome")
    async def welcome_save(request: Request):
        if hub_config.get("setup_password_hash"):
            return RedirectResponse("/setup/login", status_code=303)
        f = await request.form()
        pw, pw2 = f.get("pw", ""), f.get("pw2", "")
        if len(pw) < 8 or pw != pw2:
            return _page("Hub einrichten", '<div class="flash err">Passwort zu kurz oder nicht gleich.</div>'
                         '<a class=btn href="/setup/welcome">Zurück</a>')
        hub_config.update({"home_name": (f.get("home_name") or "Mein Zuhause").strip()[:60],
                           "lang": "pt-BR" if f.get("lang") == "pt-BR" else "de"})
        people.set_setup_password(pw)
        tok, r = new_session()
        if not people.has_owner():
            code, _ = people.create_owner("Besitzer")
            LAST_INVITE[tok] = ("Besitzer", CTX["invite_link"](code))
        FLASH[tok] = (True, "Fertig! Verbinde jetzt dein iPhone (Personen) und wähle deine Geräte-Quelle.")
        return r

    @app.get("/setup/login")
    def login_page():
        body = """<div class=card><form method=post action="/setup/login">
        <label>Hub-Passwort</label><input name=pw type=password autofocus><button>Anmelden</button></form></div>"""
        return _page("Anmelden", body)

    _login_fails = []

    @app.post("/setup/login")
    async def login(request: Request):
        now = time.time()
        _login_fails[:] = [t for t in _login_fails if now - t < 600]
        if len(_login_fails) >= 10:
            return _page("Anmelden", '<div class="flash err">Zu viele Versuche – bitte 10 Minuten warten.</div>')
        f = await request.form()
        if not people.check_setup_password(f.get("pw", "")):
            _login_fails.append(now)
            return _page("Anmelden", '<div class="flash err">Falsches Passwort.</div><a class=btn href="/setup/login">Nochmal</a>')
        _, r = new_session()
        return r

    @app.get("/setup/logout")
    def logout(request: Request):
        SESSIONS.pop(request.cookies.get("hub_session", ""), None)
        return RedirectResponse("/setup/login", status_code=303)

    # ---------------------------------------------------------------- Übersicht
    @app.get("/setup/start")
    def start(request: Request):
        tok, csrf = request.state.tok, request.state.csrf
        c = hub_config.load()
        h = CTX["home"]()
        dev_state = "nicht eingerichtet"
        if h is not None:
            try:
                n = sum(len(r["devices"]) for f in h.structure()["floors"] for r in f["rooms"])
                dev_state = f'<span class=ok>{n} Geräte</span> ({E(c["backend"])})'
            except Exception as e:
                dev_state = f'<span class=bad>{E(str(e)[:120])}</span>'
        rows = [
            ("Geräte", dev_state, "haus"),
            ("Energie (evcc)", '<span class=ok>verbunden</span>' if c["evcc"]["url"] else "nicht eingerichtet", "energie"),
            ("Klima (Daikin)", '<span class=ok>angemeldet</span>' if CTX["daikin"].auth.ready else "nicht angemeldet", "klima"),
            ("Hausgeräte (Home Connect)", '<span class=ok>angemeldet</span>' if CTX["homeconnect"].auth.ready else "nicht angemeldet", "geraete"),
            ("Fernzugriff", f'<span class=ok>{E(hub_config.public_url())}</span>' if hub_config.public_url() else "nur im Heimnetz", "fern"),
            ("Personen", f'{len(people.list_people())}', "personen"),
        ]
        table = "<table>" + "".join(f'<tr><td>{a}</td><td>{b}</td><td style="text-align:right"><a class=pill href="/setup/{t}">ändern</a></td></tr>'
                                    for a, b, t in rows) + "</table>"
        home_form = _form("/setup/save/home",
                          f'<div class=row><div>{_field("home_name", "Name des Zuhauses", c["home_name"])}</div>'
                          f'<div>{_field("place", "Ort / PLZ (für Sonnenauf- und -untergang)", "", placeholder="z. B. 82335 Berg", help_=f"Aktuell: {c["location"]["lat"]:.2f}, {c["location"]["lon"]:.2f}")}</div></div>'
                          + _lang_select(),
                          csrf)
        return _page("Übersicht", _flash(tok) + f'<div class=card>{table}</div><div class=card><h2>Zuhause</h2>{home_form}</div>'
                     f'<p class=muted>App-Adresse im Heimnetz: <code>{E(CTX["local_url"]())}</code> · <a href="/setup/logout" class=muted>Abmelden</a></p>',
                     "start", csrf)

    @app.post("/setup/save/home")
    async def save_home(request: Request):
        f = await request.form()
        changes = {"home_name": (f.get("home_name") or "Mein Zuhause").strip()[:60]}
        if f.get("lang") in ("de", "pt-BR"):
            changes["lang"] = f.get("lang")
        place = (f.get("place") or "").strip()
        msg = "Gespeichert."
        if place:
            try:
                r = requests.get("https://nominatim.openstreetmap.org/search",
                                 params={"q": place, "format": "json", "limit": 1},
                                 headers={"User-Agent": "liesenberg-home-hub"}, timeout=10)
                hit = r.json()[0]
                changes["location"] = {"lat": round(float(hit["lat"]), 2), "lon": round(float(hit["lon"]), 2)}
                msg = f"Gespeichert – Ort: {hit.get('display_name', '')[:80]}"
            except Exception:
                return _done(request.state.tok, "start", False, "Ort nicht gefunden – bitte PLZ und Ort angeben.")
        hub_config.update(changes)
        return _done(request.state.tok, "start", True, msg)

    # ---------------------------------------------------------------- Geräte-Quelle
    @app.get("/setup/haus")
    def haus(request: Request):
        tok, csrf = request.state.tok, request.state.csrf
        c = hub_config.load()
        b = c["backend"]

        def radio(v, label):
            return f'<label style="display:flex;gap:8px;align-items:center;color:var(--text)"><input style="width:auto" type=radio name=backend value="{v}" {"checked" if b == v else ""}>{label}</label>'
        choose = _form("/setup/save/backend", radio("luxor", "LUXORliving (Theben IP1)") + radio("homeassistant", "Home Assistant")
                       + radio("shelly", "Shelly (WLAN, ohne Cloud)") + radio("demo", "Demo-Haus (zum Ausprobieren)"), csrf, "Übernehmen")
        lux = _form("/setup/save/luxor",
                    '<div class=row><div>' + _field("host", "Adresse des IP1", c["luxor"]["host"], placeholder="z. B. 192.168.1.50") + '</div><div>'
                    + _field("user", "Benutzer", c["luxor"]["user"]) + '</div></div>'
                    + _field("password", "Passwort", "", "password", "leer lassen = unverändert")
                    + '<label>Projektdatei aus LUXORplug (.lxp) – Räume & Geräte kommen automatisch daraus</label><input type=file name=lxp accept=".lxp">',
                    csrf, "Speichern & testen", "multipart/form-data")
        has = c["homeassistant"]["token"]
        hass = _form("/setup/save/ha",
                     _field("url", "Home-Assistant-Adresse", c["homeassistant"]["url"], placeholder="http://homeassistant.local:8123")
                     + _field("token", "Langlebiger Zugriffstoken", "", "password", "gespeichert – leer lassen = unverändert" if has else "",
                              "In Home Assistant: Profil → Sicherheit → Langlebige Zugriffstoken → Erstellen. "
                              "Räume und Etagen werden aus HA übernommen (Bereiche → Räume)."),
                     csrf, "Speichern & testen")
        names = ""
        h = CTX["home"]()
        if h is not None:
            try:
                rooms = [r["name"] for f in h.structure()["floors"] for r in f["rooms"]]
                cur = json.load(open(os.path.join(hub_config.DATA_DIR, "room-names.json"))) if os.path.exists(os.path.join(hub_config.DATA_DIR, "room-names.json")) else {}
                inner = "".join(f'<div class=row><div style="padding-top:18px">{E(r)}</div><div><input name="rn::{E(r)}" value="{E(cur.get(r, ""))}" placeholder="eigener Name"></div></div>' for r in rooms)
                names = f'<div class=card><h2>Räume umbenennen</h2><p class=muted>Nur für die App – an der Anlage ändert sich nichts.</p>{_form("/setup/save/roomnames", inner, csrf)}</div>'
            except Exception:
                pass
        body = (_flash(tok) + f'<div class=card><h2>Woher kommen Räume und Geräte?</h2>{choose}</div>'
                + (f'<div class=card><h2>LUXORliving</h2>{lux}</div>' if b == "luxor" else "")
                + (f'<div class=card><h2>Home Assistant</h2>{hass}</div>' if b == "homeassistant" else "")
                + (_shelly_card(c, csrf) if b == "shelly" else "")
                + _doorbird_card(c, csrf)
                + _judo_card(c, csrf)
                + _gate_pico_card(c, csrf)
                + _wind_gate_card(c, csrf)
                + names)
        return _page("Geräte", body, "haus", csrf)

    def _doorbird_card(c, csrf):
        db = CTX.get("doorbird")
        if db is None:
            return ""
        d = c.get("doorbird") or {}
        steps = ('<p class=muted>Wenn jemand klingelt, kommt eine Mitteilung mit Bild aufs iPhone. '
                 'Den Benutzer findest du in der DoorBird-App unter Einstellungen → Verwaltung → Benutzer. '
                 'Er braucht die Rechte <b>API-Operator</b> und <b>Live-Bild jederzeit</b>.</p>')
        form = _form("/setup/doorbird/save",
                     '<div class=row><div>' + _field("host", "Adresse der DoorBird", d.get("host"), placeholder="leer = automatisch suchen")
                     + '</div><div>' + _field("user", "DoorBird-Benutzer", d.get("user"), placeholder="z. B. abcdef0001") + '</div></div>'
                     + _field("password", "Passwort", "", "password", "gespeichert – leer lassen = unverändert" if d.get("password") else ""),
                     csrf, "Speichern & testen")
        st = ""
        if db.configured:
            st = (f'<p class=ok>✓ verbunden mit {E(d.get("host") or "")} – wartet aufs Klingeln</p>' if db.connected
                  else f'<p class=bad>{E(db.error or "verbindet …")}</p>')
            st += _form("/setup/doorbird/test", "", csrf, "Probe-Klingeln (Push an alle mit Abo „Klingel“)")
        return f'<div class=card><h2>Türklingel (DoorBird)</h2>{steps}{form}{st}{_chime_part(csrf)}{_faces_part(csrf)}</div>'

    # ---------------------------------------------------------------- Gesichter an der Klingel (faces.py)
    def _mini(action, inner, csrf, button, cls=""):
        return (f'<form method=post action="{action}?csrf={csrf}" style="display:inline">{inner}'
                f'<button class="{cls}" style="margin-top:4px;padding:4px 10px;font-size:13px">{E(button)}</button></form>')

    def _faces_part(csrf):
        fc = CTX.get("faces")
        if fc is None:
            return ""
        intro = ('<h3>Gesichter erkennen</h3><p class=muted>Erkennt der Hub im Klingel-Bild jemanden, den du angelernt hast, '
                 'steht in der Mitteilung z. B. <b>„Jo steht vor der Tür“</b> statt „Es klingelt“. '
                 '<b>Die Tür öffnet sich dadurch nie</b> – ein Foto vor der Kamera würde sonst reichen. '
                 'Alles läuft auf dem Hub, nichts geht in eine Cloud. Gespeichert werden nur die angelernten Personen.</p>')
        toggle = _form("/setup/faces/enable",
                       f'<label style="display:flex;gap:6px;align-items:center"><input style="width:auto" type=checkbox name=enabled value=1 '
                       f'{"checked" if fc.enabled else ""}>Gesichter im Klingel-Bild erkennen</label>'
                       '<div class="muted" style="font-size:12px">Beim ersten Einschalten lädt der Hub OpenCV und zwei Modelle (ca. 80 MB) – '
                       'das dauert ein paar Minuten. Seite danach neu laden. Jeder Benutzer kann sein Gesicht auch selbst '
                       'in der App einscannen (Haustür → Mein Gesicht).</div>', csrf)
        if not fc.enabled:
            return intro + toggle
        if not fc.ready:
            st = (f'<p class=bad>{E(fc.error)}</p>' if fc.error else f'<p class=muted>⏳ {E(fc.status)}</p>')
            return intro + toggle + st
        db = CTX["doorbird"]
        names = [p["name"] for p in fc.people()]
        dl = '<datalist id=facenames>' + "".join(f'<option value="{E(n)}">' for n in names) + '</datalist>'
        # angelernte Personen
        rows = ""
        for p in fc.people():
            thumbs = "".join(
                f'<span style="display:inline-block;text-align:center;margin:0 6px 6px 0">'
                f'<img src="/setup/faces/thumb/{E(x["id"])}" style="width:56px;height:56px;object-fit:cover;border-radius:10px;display:block">'
                + _mini("/setup/faces/remove", f'<input type=hidden name=key value="{E(p["key"])}"><input type=hidden name=name value="{E(p["name"])}"><input type=hidden name=sid value="{E(x["id"])}">',
                        csrf, "×", "btn2") + '</span>' for x in p["samples"])
            app_tag = ' <span class=pill>App</span>' if p.get("pid") else ""
            rows += (f'<tr><td style="vertical-align:top;width:120px"><b>{E(p["name"])}</b>{app_tag}<br><span class=muted>{len(p["samples"])} Bild(er)</span><br>'
                     + _mini("/setup/faces/remove", f'<input type=hidden name=key value="{E(p["key"])}"><input type=hidden name=name value="{E(p["name"])}">', csrf, "Person löschen", "danger")
                     + f'</td><td>{thumbs}</td></tr>')
        known = (f'<table>{rows}</table>' if rows else '<p class=muted>Noch niemand angelernt.</p>')
        upload = _form("/setup/faces/upload",
                       '<div class=row><div><label>Name</label><input name=name list=facenames placeholder="z. B. Jo"></div>'
                       '<div><label>Fotos (gut sichtbares Gesicht, gern mehrere)</label><input type=file name=photo accept="image/jpeg,image/png" multiple></div></div>',
                       csrf, "Anlernen", "multipart/form-data")
        # Gesichter aus früheren Klingel-Bildern zuordnen
        cards = ""
        for r in db.rings:
            for i, f in enumerate(r.get("faces") or []):
                if len(cards) > 60000:
                    break
                lab = (f'<span class=ok>{E(f["name"])}</span>' if f.get("name")
                       else '<span class=muted>unbekannt</span>')
                when = time.strftime("%d.%m. %H:%M", time.localtime(r["ts"]))
                cards += (f'<div style="display:inline-block;vertical-align:top;width:150px;margin:0 8px 10px 0">'
                          f'<img src="/setup/faces/ring/{E(r["id"])}/{i}" style="width:96px;height:96px;object-fit:cover;border-radius:12px;display:block">'
                          f'<div style="font-size:12px">{when} · {lab}</div>'
                          + _mini("/setup/faces/assign", f'<input type=hidden name=rid value="{E(r["id"])}"><input type=hidden name=i value={i}>'
                                  f'<input name=name list=facenames placeholder="Wer ist das?" style="padding:4px 8px;font-size:13px">', csrf, "Zuordnen", "btn2")
                          + '</div>')
        scan = '<p class=muted>⏳ Klingel-Bilder werden durchsucht – Seite gleich neu laden.</p>' if db._scanning else ""
        rings = (f'<h3 style="margin-top:14px">Gesichter aus den letzten Klingel-Bildern</h3>{scan}'
                 + (cards or '<p class=muted>In den gespeicherten Klingel-Bildern ist (noch) kein Gesicht zu sehen. '
                    'Tipp: vor die DoorBird stellen und oben „Probe-Klingeln“ drücken.</p>'))
        return (intro + toggle + '<p class=ok>✓ bereit</p>' + dl + '<h3>Angelernt</h3>' + known
                + '<h3 style="margin-top:14px">Foto hochladen</h3>' + upload + rings
                + '<p class=muted style="font-size:12px">3–5 Bilder je Person helfen (Tag/Abend, mit Mütze oder Brille). '
                  'Wird jemand falsch erkannt, das falsche Bild bei der Person löschen.</p>')

    @app.post("/setup/faces/enable")
    async def faces_enable(request: Request):
        f = await request.form()
        on = bool(f.get("enabled"))
        CTX["faces"].enable(on)
        return _done(request.state.tok, "haus", True,
                     "Gesichtserkennung wird eingerichtet – das dauert ein paar Minuten." if on and not CTX["faces"].ready
                     else ("Gesichtserkennung an." if on else "Gesichtserkennung aus."))

    @app.get("/setup/faces/thumb/{sid}")
    def faces_thumb(sid: str):
        p = CTX["faces"].thumb_path(sid)
        if not p:
            return Response(status_code=404)
        with open(p, "rb") as fh:
            return Response(fh.read(), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/setup/faces/ring/{rid}/{i}")
    def faces_ring_crop(rid: str, i: int):
        db, fc = CTX["doorbird"], CTX["faces"]
        r, p = db.ring_by_id(rid), db.image_path(rid)
        fl = (r or {}).get("faces") or []
        if not p or not (0 <= i < len(fl)):
            return Response(status_code=404)
        with open(p, "rb") as fh:
            data = fc.crop(fh.read(), fl[i]["box"], 192)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"}) if data else Response(status_code=404)

    @app.post("/setup/faces/upload")
    async def faces_upload(request: Request):
        f = await request.form()
        name = (f.get("name") or "").strip()
        ok, bad = 0, []
        for up in f.getlist("photo"):
            if not getattr(up, "filename", ""):
                continue
            data = await up.read()
            if len(data) > 25_000_000:
                bad.append(f"{up.filename}: zu groß")
                continue
            try:
                await asyncio.to_thread(CTX["faces"].enroll, name, data, "upload")
                ok += 1
            except Exception as e:
                bad.append(f"{up.filename}: {e}")
        if ok:
            CTX["doorbird"].rescan_faces()
        if not ok and not bad:
            return _done(request.state.tok, "haus", False, "Bitte Namen und mindestens ein Foto angeben.")
        return _done(request.state.tok, "haus", ok > 0,
                     (f"{ok} Bild(er) für {name} angelernt." if ok else "Nichts angelernt.") + (" · " + " · ".join(bad) if bad else ""))

    @app.post("/setup/faces/assign")
    async def faces_assign(request: Request):
        f = await request.form()
        db = CTX["doorbird"]
        rid, name = f.get("rid") or "", (f.get("name") or "").strip()
        try:
            i = int(f.get("i") or -1)
            r, p = db.ring_by_id(rid), db.image_path(rid)
            face = ((r or {}).get("faces") or [])[i] if i >= 0 else None
            if not (p and face):
                raise ValueError("Bild nicht mehr vorhanden")
            with open(p, "rb") as fh:
                await asyncio.to_thread(CTX["faces"].enroll, name, fh.read(), f"ring:{rid}", face)
        except Exception as e:
            return _done(request.state.tok, "haus", False, f"Zuordnen: {e}")
        db.rescan_faces()
        return _done(request.state.tok, "haus", True, f"Als {name} angelernt.")

    @app.post("/setup/faces/remove")
    async def faces_remove(request: Request):
        f = await request.form()
        name = f.get("name") or ""
        CTX["faces"].remove(f.get("key") or "", f.get("sid") or None)
        CTX["doorbird"].rescan_faces()
        return _done(request.state.tok, "haus", True, f"Bild von {name} gelöscht." if f.get("sid") else f"{name} gelöscht.")

    def _chime_part(csrf):
        ch = CTX.get("chime")
        if ch is None:
            return ""
        if not ch.available:
            return '<h3>Gong auf den HomePods</h3><p class=bad>Musik-Anbindung (pyatv) nicht verfügbar – kein Gong möglich.</p>'
        import doorbell_chime
        from datetime import datetime
        s = ch.settings()
        excl = set(s["exclude"] or [])
        m = CTX.get("music")
        spk = m.speakers() if m is not None else []
        boxes = "".join(f'<label style="display:inline-flex;gap:4px;margin-right:12px"><input style="width:auto" type=checkbox '
                        f'name="spk::{E(x["id"])}" value=1 {"" if x["id"] in excl else "checked"}>{E(x["name"])}</label>'
                        for x in spk) or '<span class=muted>Noch keine Lautsprecher gefunden (Musik-Seite in der App einmal öffnen).</span>'
        rep = "".join(f'<option value={n} {"selected" if int(s["repeat"] or 2) == n else ""}>{n}×</option>' for n in (1, 2, 3))
        nv = "" if s["night_volume"] is None else s["night_volume"]
        inner = (f'<label style="display:flex;gap:6px;align-items:center"><input style="width:auto" type=checkbox name=enabled value=1 '
                 f'{"checked" if s["enabled"] else ""}>Beim Klingeln „Ding-Dong“ auf den HomePods spielen</label>'
                 '<div class=row><div>' + _field("volume", "Lautstärke (0–100)", s["volume"], "number")
                 + '</div><div><label>Wie oft</label><select name=repeat>' + rep + '</select></div></div>'
                 '<div class=row><div>' + _field("night_volume", "Lautstärke nachts", nv, "number", "leer = wie tagsüber",
                                                 "0 = nachts kein Gong (nur Push)")
                 + '</div><div>' + _field("night_from", "Nacht von", s["night_from"], placeholder="22:00")
                 + '</div><div>' + _field("night_to", "bis", s["night_to"], placeholder="07:00") + '</div></div>'
                 f'<label>Diese Lautsprecher klingeln</label><div style="margin:6px 0 10px">{boxes}</div>')
        last = ""
        if ch.last:
            res = ", ".join(f'{E(k)}: {"✓" if v == "ok" else E(v)}' for k, v in ch.last["speakers"].items()) or "keine Lautsprecher"
            last = f'<p class=muted>Zuletzt ({datetime.fromtimestamp(ch.last["ts"]).strftime("%d.%m. %H:%M")}, Lautstärke {ch.last["volume"]}): {res}</p>'
        jetzt = doorbell_chime.volume_now(s)
        return ('<h3>Gong auf den HomePods</h3><p class=muted>Klingelt es, spielt der Hub sofort einen Gong auf allen HomePods '
                '(AirPlay). Läuft gerade Musik, wird sie kurz unterbrochen, danach geht die Lautstärke zurück. '
                'Am HomePod muss in der Home-App „Zugriff auf Lautsprecher und TV: Alle im selben Netzwerk“ erlaubt sein. '
                f'Jetzt gilt Lautstärke {jetzt}.</p>'
                + _form("/setup/doorbird/chime", inner, csrf) + last
                + _form("/setup/doorbird/chime/test", "", csrf, "Gong testen"))

    @app.post("/setup/doorbird/chime")
    async def doorbird_chime_save(request: Request):
        f = await request.form()

        def num(k, default, empty=None):
            v = (f.get(k) or "").strip()
            if v == "":
                return empty
            try:
                return max(0, min(100, int(float(v))))
            except ValueError:
                return default

        def hm(k, default):
            v = (f.get(k) or "").strip()
            try:
                h, mi = v.split(":")
                return f"{int(h) % 24:02d}:{int(mi) % 60:02d}"
            except ValueError:
                return default

        m = CTX.get("music")
        known = [x["id"] for x in m.speakers()] if m is not None else []
        old = CTX["chime"].settings()
        # Lautsprecher, die gerade nicht gefunden wurden, behalten ihre alte Einstellung
        excl = [i for i in known if not f.get(f"spk::{i}")] + [i for i in old["exclude"] or [] if i not in known]
        hub_config.update({"doorbird": {"chime": {
            "enabled": bool(f.get("enabled")), "volume": num("volume", old["volume"], old["volume"]),
            "night_volume": num("night_volume", old["night_volume"]), "repeat": num("repeat", 2, 2) or 1,
            "night_from": hm("night_from", old["night_from"]), "night_to": hm("night_to", old["night_to"]),
            "exclude": excl}}})
        return _done(request.state.tok, "haus", True, "Gong-Einstellungen gespeichert.")

    @app.post("/setup/doorbird/chime/test")
    async def doorbird_chime_test(request: Request):
        import asyncio
        try:
            r = await asyncio.to_thread(CTX["chime"].ring, True)
        except Exception as e:
            return _done(request.state.tok, "haus", False, f"Gong: {e}")
        if not r or not r["speakers"]:
            return _done(request.state.tok, "haus", False, "Kein Lautsprecher gefunden oder alle abgewählt.")
        bad = {k: v for k, v in r["speakers"].items() if v != "ok"}
        if bad:
            return _done(request.state.tok, "haus", False,
                         "Gong gespielt, aber nicht überall: " + ", ".join(f"{k} ({v})" for k, v in bad.items()))
        return _done(request.state.tok, "haus", True, f"Gong auf {len(r['speakers'])} Lautsprechern gespielt.")

    @app.post("/setup/doorbird/save")
    async def doorbird_save(request: Request):
        import asyncio
        f = await request.form()
        ch = {"host": (f.get("host") or "").strip().replace("http://", "").rstrip("/"),
              "user": (f.get("user") or "").strip()}
        if (f.get("password") or "").strip():
            ch["password"] = f.get("password").strip()
        hub_config.update({"doorbird": ch})
        try:
            info = await asyncio.to_thread(CTX["doorbird"].test)
            host = hub_config.get("doorbird.host")
            return _done(request.state.tok, "haus", True,
                         f"DoorBird verbunden ({host}, Firmware {info.get('firmware') or '?'}).")
        except Exception as e:
            CTX["doorbird"].error = str(e)[:160]
            return _done(request.state.tok, "haus", False, f"DoorBird: {e}")

    @app.post("/setup/doorbird/test")
    async def doorbird_test(request: Request):
        import asyncio
        e = await asyncio.to_thread(CTX["doorbird"].ring, True)
        return _done(request.state.tok, "haus", True,
                     "Probe-Klingeln geschickt" + (" mit Bild." if e and e.get("image") else " – aber ohne Bild (Recht „Live-Bild“ fehlt?)."))

    def _judo_card(c, csrf):
        j = CTX.get("judo")
        if j is None:
            return ""
        d = c.get("judo") or {}
        steps = ('<p class=muted>Wasserverbrauch, Salzvorrat und Wasser absperren (i-safe) in der App. '
                 'Das JUDO Connectivity-Modul muss im WLAN/LAN sein (Einrichtung über sein WLAN „Judo Connectivity“, '
                 'http://192.168.4.1). Am besten in der FRITZ!Box eine feste IP vergeben. '
                 'Ab Werk: Benutzer <b>admin</b>, Passwort <b>Connectivity</b>.</p>')
        form = _form("/setup/judo/save",
                     '<div class=row><div>' + _field("host", "Adresse des Moduls", d.get("host"), placeholder="z. B. 192.168.178.60")
                     + '</div><div>' + _field("user", "Benutzer", d.get("user") or "admin") + '</div></div>'
                     + _field("password", "Passwort", "", "password",
                              "gespeichert – leer lassen = unverändert" if d.get("password") else "leer = Werkseinstellung"),
                     csrf, "Speichern & testen")
        st = ""
        if j.configured:
            info = j.info or {}
            st = (f'<p class=ok>✓ verbunden: {E(info.get("type") or "JUDO")} Nr. {E(info.get("number") or "?")}, '
                  f'Software {E(info.get("version") or "?")}</p>' if j.connected
                  else f'<p class=bad>{E(j.error or "verbindet …")}</p>')
        return f'<div class=card><h2>Wasser (JUDO-Enthärtung)</h2>{steps}{form}{st}</div>'

    def _gate_pico_card(c, csrf):
        gps = CTX.get("gate_picos") or ({"sued": CTX["gate_pico"]} if CTX.get("gate_pico") is not None else None)
        if not gps:
            return ""
        chk = lambda name, on, label: (f'<label style="display:flex;gap:8px;align-items:center;color:var(--text)">'
                                       f'<input style="width:auto" type=checkbox name={name} value=1 {"checked" if on else ""}>{E(label)}</label>')
        parts = []
        for key, title in (("sued", "Tor Süd"), ("nord", "Tor Nord")):
            gp = gps.get(key)
            if gp is None:
                continue
            d = gp.cfg()
            form = _form("/setup/gate_pico/save",
                         f'<input type=hidden name=gate value={key}>'
                         + _field("url", f"Adresse Tor-Pico {title}", d.get("url"),
                                  placeholder="z. B. http://192.168.178.54" if key == "sued" else "z. B. http://192.168.178.126",
                                  help_="Leer = aus. Der Hub liest GET /status (Motor, Lichtschranke, Endlagen) und schickt "
                                        "Auf / Zu / Stopp aus der App an den Pico.")
                         + chk("enabled", d.get("enabled"), "Abfragen und in der App zeigen")
                         + chk("commands", d.get("commands", True), "Auf / Zu / Stopp aus der App erlauben")
                         + chk("start_only", d.get("start_only", True), "Nur „Start“-Taste in der App (wie Handsender: Auf/Stopp/Zu)")
                         + chk("push_offline", d.get("push_offline", True), "Mitteilung, wenn der Pico ausfällt (nach 1 Minute)")
                         + chk("use_for_gate", d.get("use_for_gate"), "Für die Torstellung verwenden (Fußgänger, Tor zu, Windalarm)")
                         + chk("pedestrian_pico", d.get("pedestrian_pico"), "Fußgänger-Ablauf im Pico fahren (ab Pico-Firmware 2.5.0)")
                         + chk("push_photocell", d.get("push_photocell"), "Mitteilung, wenn die Lichtschranke beim Zufahren unterbricht"),
                         csrf, "Speichern")
            st = ""
            if gp.active():
                i = gp.info()
                st = (f'<p class=ok>✓ online: {E(i.get("text") or "")}, Firmware {E(i.get("version") or "?")}</p>' if i.get("online")
                      else f'<p class=bad>offline: {E(i.get("error") or "verbindet …")}</p>')
            parts.append(f'<h3>{title}</h3>{form}{st}')
        return ('<div class=card><h2>Tor-Picos</h2><p class=muted>Tor Süd liest die Lichtschranke für beide Tore. '
                'Fällt ein Pico aus, bekommen alle mit Tor-Recht eine Mitteilung.</p>' + "".join(parts) + '</div>')

    def _wind_gate_card(c, csrf):
        d = {"enabled": True, "gates": ["sued"], "source": "speed", "kmh": 50, "seconds": 60, "clear_min": 10,
             **(c.get("wind_gate") or {})}
        src = "".join(f'<option value="{k}" {"selected" if d.get("source") == k else ""}>{n}</option>'
                      for k, n in (("speed", "Windstärke messen (Hub)"), ("knx", "KNX-Windalarm der Wetterstation")))
        chk = lambda name, on, label: (f'<label style="display:flex;gap:8px;align-items:center;color:var(--text)">'
                                       f'<input style="width:auto" type=checkbox name={name} value=1 {"checked" if on else ""}>{E(label)}</label>')
        gates = d.get("gates") or []
        form = _form("/setup/wind_gate/save",
                     chk("enabled", d.get("enabled", True), "Bei Windalarm Tor schließen")
                     + chk("g_sued", "sued" in gates, "Tor Süd") + chk("g_nord", "nord" in gates, "Tor Nord")
                     + f'<label>Auslöser</label><select name=source>{src}</select>'
                     + '<div class=row><div>' + _field("kmh", "Windalarm ab km/h (Durchschnitt)", d.get("kmh"), "number")
                     + '</div><div>' + _field("seconds", "über Sekunden", d.get("seconds"), "number")
                     + '</div><div>' + _field("clear_min", "vorbei nach Minuten ruhig", d.get("clear_min"), "number") + '</div></div>',
                     csrf, "Speichern")
        return (f'<div class=card><h2>Wind → Tor</h2><p class=muted>Einzelne Böen lösen nicht aus – zählt der Durchschnitt '
                f'über die eingestellten Sekunden. Das Tor geht danach nicht von selbst wieder auf.</p>{form}</div>')

    @app.post("/setup/wind_gate/save")
    async def wind_gate_save(request: Request):
        f = await request.form()

        def num(k, default, lo, hi):
            try:
                v = max(lo, min(hi, float(str(f.get(k) or "").replace(",", "."))))
                return int(v) if v == int(v) else v
            except ValueError:
                return default
        ch = {"enabled": bool(f.get("enabled")),
              "gates": [k for k in ("sued", "nord") if f.get("g_" + k)],
              "source": f.get("source") if f.get("source") in ("speed", "knx") else "speed",
              "kmh": num("kmh", 50, 5, 200), "seconds": num("seconds", 60, 5, 1800),
              "clear_min": num("clear_min", 10, 1, 240)}
        ch["kmh_v"] = 2                       # 2.66.8: gespeicherter Wert ist bewusst gewählt – nicht mehr migrieren
        hub_config.update({"wind_gate": ch})
        return _done(request.state.tok, "haus", True, "Wind → Tor gespeichert.")

    @app.post("/setup/gate_pico/save")
    async def gate_pico_save(request: Request):
        f = await request.form()
        url = (f.get("url") or "").strip().rstrip("/")
        if url and not url.startswith(("http://", "https://")):
            url = "http://" + url
        gate = f.get("gate") if f.get("gate") in ("sued", "nord") else "sued"
        hub_config.update({"gate_picos": {gate: {"url": url, "enabled": bool(f.get("enabled")) and bool(url),
                                                 "commands": bool(f.get("commands")),
                                                 "start_only": bool(f.get("start_only")),
                                                 "push_offline": bool(f.get("push_offline")),
                                                 "use_for_gate": bool(f.get("use_for_gate")),
                                                 "pedestrian_pico": bool(f.get("pedestrian_pico")),
                                                 "push_photocell": bool(f.get("push_photocell"))}}})
        name = "Tor Süd" if gate == "sued" else "Tor Nord"
        return _done(request.state.tok, "haus", True, f"Tor-Pico {name} gespeichert." if url else f"Tor-Pico {name} ausgeschaltet.")

    @app.post("/setup/judo/save")
    async def judo_save(request: Request):
        import asyncio
        f = await request.form()
        ch = {"host": __import__("judo").clean_host(f.get("host")),
              "user": (f.get("user") or "admin").strip()}
        if (f.get("password") or "").strip():
            ch["password"] = f.get("password").strip()
        hub_config.update({"judo": ch})
        if not ch["host"]:
            return _done(request.state.tok, "haus", True, "JUDO ausgeschaltet.")
        try:
            info = await asyncio.to_thread(CTX["judo"].test)
            return _done(request.state.tok, "haus", True,
                         f"JUDO verbunden: {info.get('type')}" + (f" Nr. {info['number']}." if info.get("number") else "."))
        except Exception as e:
            CTX["judo"].error = str(e)[:160]
            return _done(request.state.tok, "haus", False, f"JUDO: {e}")

    @app.post("/setup/save/backend")
    async def save_backend(request: Request):
        f = await request.form()
        v = f.get("backend")
        if v not in ("luxor", "homeassistant", "shelly", "demo"):
            return _done(request.state.tok, "haus", False, "Bitte eine Quelle wählen.")
        hub_config.update({"backend": v})
        CTX["reset_backend"]()
        return _done(request.state.tok, "haus")

    @app.post("/setup/save/luxor")
    async def save_luxor(request: Request):
        f = await request.form()
        ch = {"host": (f.get("host") or "").strip(), "user": (f.get("user") or "admin").strip()}
        if f.get("password"):
            ch["password"] = f.get("password")
        hub_config.update({"luxor": ch, "backend": "luxor"})
        CTX["luxor"].reset()
        CTX["reset_backend"]()
        up = f.get("lxp")
        msg = []
        if up is not None and getattr(up, "filename", ""):
            data = await up.read()
            import lxp
            dest = os.path.join(hub_config.DATA_DIR, "project.lxp")
            tmp = dest + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
            try:
                p = lxp.parse(tmp)
                os.replace(tmp, dest)
                msg.append(f"Projekt übernommen: {sum(len(r['functions']) for fl in p['floors'] for r in fl['rooms'])} Geräte")
            except Exception as e:
                os.remove(tmp)
                return _done(request.state.tok, "haus", False, f".lxp nicht lesbar: {e}")
        try:
            v = CTX["luxor"].get(1)
            msg.append("Verbindung zum IP1 ok" + (f" (Wind {v})" if v is not None else ""))
            ok = True
        except Exception as e:
            msg.append(f"IP1 nicht erreichbar: {e}")
            ok = False
        return _done(request.state.tok, "haus", ok, " · ".join(msg))

    @app.post("/setup/save/ha")
    async def save_ha(request: Request):
        f = await request.form()
        ch = {"url": (f.get("url") or "").strip().rstrip("/")}
        if f.get("token"):
            ch["token"] = f.get("token").strip()
        hub_config.update({"homeassistant": ch, "backend": "homeassistant"})
        CTX["reset_backend"]()
        try:
            h = CTX["home"]()
            n = sum(len(r["devices"]) for fl in h.structure()["floors"] for r in fl["rooms"])
            return _done(request.state.tok, "haus", True, f"Home Assistant verbunden – {n} Geräte gefunden.")
        except Exception as e:
            return _done(request.state.tok, "haus", False, f"Home Assistant: {e}")

    def _shelly_card(c, csrf):
        devs = (c.get("shelly") or {}).get("devices") or []
        kinds = [("light", "Licht / Schalter"), ("dimmer", "Dimmer"), ("blind", "Rollladen"), ("other", "Gerät (nur Strom messen)"),
                 ("gate", "Tor / Tür (Impuls)")]
        rows = ""
        for dv in devs:
            for ch in dv.get("channels") or []:
                key = f"{dv['ip']}|{ch['ch']}"
                opts = "".join(f'<option value="{k}" {"selected" if ch.get("kind") == k else ""}>{E(t)}</option>' for k, t in kinds)
                rows += (f'<tr><td style="white-space:nowrap"><b>{E(dv.get("model") or "Shelly")}</b><br><span class=muted>{E(dv["ip"])} · Kanal {ch["ch"]}</span></td>'
                         f'<td><input name="n::{key}" value="{E(ch.get("name") or "")}" placeholder="Name"></td>'
                         f'<td><input name="r::{key}" value="{E(ch.get("room") or "")}" placeholder="Raum"></td>'
                         f'<td><input name="f::{key}" value="{E(ch.get("floor") or "")}" placeholder="Etage"></td>'
                         f'<td><select name="k::{key}">{opts}</select></td>'
                         f'<td><label style="display:flex;gap:6px;align-items:center;margin:0"><input style="width:auto" type=checkbox name="h::{key}" {"checked" if ch.get("hidden") else ""}>aus</label></td></tr>')
        table = (_form("/setup/save/shelly", f'<div style="overflow-x:auto"><table>{rows}</table></div>', csrf)
                 if rows else '<p class=muted>Noch keine Shelly-Geräte – unten suchen.</p>')
        scan = _form("/setup/shelly/scan", _field("net", "Netz (leer = automatisch)", "", placeholder="z. B. 192.168.0.0/24")
                     + _field("ip", "oder eine Adresse von Hand", "", placeholder="z. B. 192.168.0.40"), csrf, "Im WLAN suchen")
        return (f'<div class=card><h2>Shelly</h2><p class=muted>Die Geräte werden direkt im Heimnetz angesprochen – ohne Shelly-Cloud. '
                f'Tipp: Jedem Shelly im Router eine feste Adresse geben. „aus“ blendet einen Kanal in der App aus.</p>{table}</div>'
                f'<div class=card><h2>Shelly suchen</h2>{scan}</div>')

    @app.post("/setup/shelly/scan")
    async def shelly_scan(request: Request):
        import asyncio
        import shelly
        f = await request.form()
        try:
            if (f.get("ip") or "").strip():
                p = shelly.probe(f.get("ip").strip(), timeout=3)
                found = [p] if p else []
            else:
                found = await asyncio.to_thread(shelly.scan, (f.get("net") or "").strip() or None)
        except ValueError as e:
            return _done(request.state.tok, "haus", False, f"Netz ungültig: {e}")
        cfg = hub_config.get("shelly") or {"devices": []}
        devs = cfg.get("devices") or []
        known = {d["ip"] for d in devs}
        added, locked = 0, 0
        for p in found:
            if p["ip"] in known:
                continue
            if p.get("auth"):
                locked += 1
                continue
            try:
                chans = await asyncio.to_thread(shelly.Device(p).channels)
            except Exception:
                continue
            devs.append({"ip": p["ip"], "gen": p["gen"], "model": p["model"], "name": p.get("name"),
                         "channels": [{"ch": ch, "kind": k, "name": (p.get("name") or p["model"] or "Shelly") + (f" {ch + 1}" if len(chans) > 1 else ""),
                                       "room": "", "floor": ""} for ch, k in chans]})
            added += 1
        hub_config.update({"shelly": {"devices": devs}, "backend": "shelly"})
        CTX["reset_backend"]()
        msg = f"{len(found)} Shelly gefunden, {added} neu übernommen."
        if locked:
            msg += f" {locked} mit Passwort-Schutz übersprungen (in der Shelly-App die Anmeldung abschalten oder hier später unterstützen)."
        return _done(request.state.tok, "haus", bool(found), msg if found else "Kein Shelly gefunden – sind Hub und Shelly im selben WLAN?")

    @app.post("/setup/save/shelly")
    async def save_shelly(request: Request):
        f = await request.form()
        cfg = hub_config.get("shelly") or {"devices": []}
        for dv in cfg.get("devices") or []:
            for ch in dv.get("channels") or []:
                key = f"{dv['ip']}|{ch['ch']}"
                if f"n::{key}" in f:
                    ch["name"] = (f.get(f"n::{key}") or "").strip()[:40]
                    ch["room"] = (f.get(f"r::{key}") or "").strip()[:40]
                    ch["floor"] = (f.get(f"f::{key}") or "").strip()[:40]
                    k = f.get(f"k::{key}")
                    if k in ("light", "dimmer", "blind", "other", "gate"):
                        ch["kind"] = k
                    ch["hidden"] = bool(f.get(f"h::{key}"))
        hub_config.update({"shelly": cfg})
        CTX["reset_backend"]()
        return _done(request.state.tok, "haus")

    @app.post("/setup/save/roomnames")
    async def save_roomnames(request: Request):
        f = await request.form()
        names = {k[4:]: v.strip() for k, v in f.items() if k.startswith("rn::") and v.strip()}
        path = os.path.join(hub_config.DATA_DIR, "room-names.json")
        with open(path, "w") as fh:
            json.dump(names, fh, ensure_ascii=False, indent=2)
        return _done(request.state.tok, "haus")

    # ---------------------------------------------------------------- Energie
    @app.get("/setup/energie")
    def energie(request: Request):
        tok, csrf = request.state.tok, request.state.csrf
        url = hub_config.get("evcc.url")
        form = _form("/setup/save/evcc", _field("url", "evcc-Adresse", url, placeholder="http://192.168.1.20:7070",
                                                 help_="Leer lassen und „Suchen“ drücken – der Hub sucht evcc im Heimnetz."), csrf, "Speichern / Suchen")
        sites = _pv_sites_card(url, csrf)
        pr = hub_config.get("prices", {}) or {}
        fmt = lambda v: "" if v is None else str(v).replace(".", ",")
        prices = _form("/setup/save/prices",
                       '<div class=row><div>' + _field("import", "Bezugspreis (€/kWh)", fmt(pr.get("import")), placeholder="0,32")
                       + '</div><div>' + _field("export", "Einspeisevergütung (€/kWh)", fmt(pr.get("export")), placeholder="0,08")
                       + '</div></div>' + _field("base_month", "Grundgebühr (€/Monat, optional)", fmt(pr.get("base_month")), placeholder="12,50"),
                       csrf)
        prices = (f'<div class=card><h2>Strompreise</h2><p class=muted>Für die Kostenübersicht in der App (Bezug, Einspeisung, gespart). '
                  f'Gilt für das ganze Haus – in der App können Besitzer und Vollzugriff die Preise auch ändern.</p>{prices}</div>')
        return _page("Energie", _flash(tok) + f'<div class=card><h2>evcc</h2><p class=muted>PV, Akku, Netz und Wallbox kommen aus <a style="color:var(--sun)" href="https://evcc.io">evcc</a>.</p>{form}</div>' + sites + prices, "energie", csrf)

    @app.post("/setup/save/prices")
    async def save_prices(request: Request):
        f = await request.form()
        new = {}
        for k, hi in (("import", 5), ("export", 5), ("base_month", 500)):
            v = (f.get(k) or "").strip().replace(",", ".").replace("€", "").strip()
            if not v:
                new[k] = None
                continue
            try:
                n = float(v)
            except ValueError:
                return _done(request.state.tok, "energie", False, f"Ungültige Zahl: {f.get(k)}")
            if not 0 <= n <= hi:
                return _done(request.state.tok, "energie", False, f"Wert außerhalb des Bereichs: {f.get(k)}")
            new[k] = n
        hub_config.update({"prices": new})
        return _done(request.state.tok, "energie", True, "Strompreise gespeichert.")

    def _pv_sites_card(url, csrf):
        """Pro PV-Quelle aus evcc: gehört sie zum Haus oder zu einem Nebengebäude? (für das Bild in der App)"""
        if not url:
            return ""
        try:
            st = requests.get(url.rstrip("/") + "/api/state", timeout=5).json()
            st = st.get("result", st)
            titles = [s.get("title") or "" for s in st.get("pv") or [] if isinstance(s, dict)]
        except Exception:
            return ""
        if not titles:
            return ""
        cur = hub_config.get("evcc.sites", {}) or {}
        rows = "".join(
            f'<div class=row><div><label>{E(t or "(ohne Namen)")}</label></div><div><select name="site::{E(t)}">'
            f'<option value=house{"" if cur.get(t) == "other" else " selected"}>Haus</option>'
            f'<option value=other{" selected" if cur.get(t) == "other" else ""}>Nebengebäude</option></select></div></div>'
            for t in titles)
        form = _form("/setup/save/pvsites", rows, csrf)
        return (f'<div class=card><h2>Wechselrichter</h2><p class=muted>Alle Quellen „Haus“ werden in der App auf dem Hausdach zusammengezählt. '
                f'Quellen „Nebengebäude“ erscheinen als zweites Gebäude (Name aus evcc, z. B. Hütte).</p>{form}</div>')

    @app.post("/setup/save/pvsites")
    async def save_pvsites(request: Request):
        f = await request.form()
        sites = {k[6:]: ("other" if v == "other" else "house") for k, v in f.items() if k.startswith("site::")}
        hub_config.update({"evcc": {"sites": sites}})
        return _done(request.state.tok, "energie")

    @app.post("/setup/save/evcc")
    async def save_evcc(request: Request):
        f = await request.form()
        url = (f.get("url") or "").strip().rstrip("/")
        if not url:
            url = _find_evcc()
            if not url:
                return _done(request.state.tok, "energie", False, "evcc nicht gefunden – bitte Adresse eintragen.")
        try:
            requests.get(url + "/api/state", timeout=5).raise_for_status()
        except Exception as e:
            return _done(request.state.tok, "energie", False, f"evcc unter {url} nicht erreichbar: {e}")
        hub_config.update({"evcc": {"url": url}})
        return _done(request.state.tok, "energie", True, f"evcc gefunden: {url}")

    # ---------------------------------------------------------------- Klima (Daikin)
    @app.get("/setup/klima")
    def klima(request: Request):
        tok, csrf = request.state.tok, request.state.csrf
        c = hub_config.load()["daikin"]
        pub = hub_config.public_url()
        redirect = (pub + "/daikin/callback") if pub else None
        steps = f"""<ol class=muted style="padding-left:18px">
          <li>Auf <a style="color:var(--sun)" href="https://developer.cloud.daikineurope.com" target=_blank>developer.cloud.daikineurope.com</a> mit deinem Daikin-Konto anmelden → „Create application“.</li>
          <li>Als Redirect-URI eintragen: {f'<code>{E(redirect)}</code>' if redirect else '<b class=bad>erst Fernzugriff einrichten</b> (Daikin verlangt eine https-Adresse)'}</li>
          <li>Client-ID und Client-Secret hier eintragen, dann „Mit Daikin anmelden“.</li></ol>
          <p class=muted style="font-size:12px">Daikin erlaubt 200 Abfragen pro Tag – der Hub fragt deshalb alle 10 Minuten.</p>"""
        form = _form("/setup/save/daikin", '<div class=row><div>' + _field("client_id", "Client-ID", c["client_id"]) + '</div><div>'
                     + _field("client_secret", "Client-Secret", "", "password", "gespeichert – leer = unverändert" if c["client_secret"] else "") + '</div></div>', csrf)
        login = ""
        if c["client_id"] and redirect:
            login = f'<a class=btn href="/setup/daikin/login">Mit Daikin anmelden</a> ' + (
                '<span class=ok>✓ angemeldet</span>' if CTX["daikin"].auth.ready else "")
        return _page("Klima", _flash(tok) + _heatplan(csrf) + f'<div class=card><h2>Daikin (Onecta)</h2>{steps}{form}{login}</div>', "klima", csrf)

    def _heatplan(csrf):
        """Heizplan je Raum: Nachtabsenkung + Sonnen-Extra (siehe nightheat.py)."""
        nh = CTX.get("nightheat")
        rooms = nh.get()["rooms"] if nh else []
        if not rooms:
            return ""
        chk = lambda n, on, label: (f'<label style="display:flex;gap:6px;align-items:center"><input style="width:auto" '
                                    f'type=checkbox name={n} value=1 {"checked" if on else ""}>{E(label)}</label>')
        days = "MoDiMiDoFrSaSo"
        out = []
        for r in rooms:
            sc = r["sun"]
            dsel = "".join(f'<label style="display:inline-flex;gap:4px;margin-right:8px"><input style="width:auto" type=checkbox '
                           f'name=d{i} value=1 {"checked" if i in r["days"] else ""}>{days[2 * i:2 * i + 2]}</label>' for i in range(7))
            state = (' <span class=pill>gerade abgesenkt</span>' if r["active"] else "") + (
                ' <span class=pill>Sonnen-Extra läuft</span>' if sc.get("active") else "")
            inner = (f'<input type=hidden name=id value="{E(r["id"])}">' + chk("on", r["enabled"], "Nachts absenken")
                     + '<div class=row><div>' + _field("start", "Ab", r["start"], "time") + '</div><div>'
                     + _field("end", "Bis", r["end"], "time") + '</div><div>'
                     + _field("night", "Nacht-Soll (°C)", r["night"], "text") + '</div></div>'
                     + f'<label>Abende</label>{dsel}'
                     + chk("sun", sc["enabled"], "Sonnen-Extra vor Sonnenuntergang")
                     + '<div class=row><div>' + _field("plus", "Plus (°C)", sc["plus"], "text") + '</div><div>'
                     + _field("before", "Minuten vor Sonnenuntergang", sc["before"], "number") + '</div></div>'
                     + '<div class=row><div>' + _field("surplus", "Mindestens übrig (W)", sc["surplus"], "number") + '</div><div>'
                     + _field("soc", "Akku mindestens (%)", sc["soc"], "number") + '</div></div>')
            out.append(f'<h3 style="margin:16px 0 0">{E(r["room"])} · {E(r["name"])}{state}</h3>'
                       + _form("/setup/save/heatplan", inner, csrf))
        return ('<div class=card><h2>Heizplan je Raum</h2><p class=muted>Nachts Soll-Temperatur runter, morgens zurück auf den '
                'Wert von vorher. Sonnen-Extra: kurz vor Sonnenuntergang ein paar Grad mehr, solange Sonnenstrom übrig ist.</p>'
                + "".join(out) + '</div>')

    @app.post("/setup/save/heatplan")
    async def save_heatplan(request: Request):
        f = {k: str(v).replace(",", ".").strip() for k, v in (await request.form()).items()}
        try:
            CTX["nightheat"].update(f.get("id") or "", {
                "enabled": bool(f.get("on")), "days": [i for i in range(7) if f.get(f"d{i}")],
                "start": f.get("start"), "end": f.get("end"), "night": float(f.get("night") or 17),
                "sun": {"enabled": bool(f.get("sun")), "plus": float(f.get("plus") or 1.5),
                        "before": int(float(f.get("before") or 120)), "surplus": int(float(f.get("surplus") or 1500)),
                        "soc": int(float(f.get("soc") or 80))}}, "Einrichtung")
        except (KeyError, ValueError, TypeError) as e:
            return _done(request.state.tok, "klima", False, f"Nicht gespeichert: {e}")
        return _done(request.state.tok, "klima")

    @app.post("/setup/save/daikin")
    async def save_daikin(request: Request):
        f = await request.form()
        ch = {"client_id": (f.get("client_id") or "").strip()}
        if f.get("client_secret"):
            ch["client_secret"] = f.get("client_secret").strip()
        hub_config.update({"daikin": ch})
        return _done(request.state.tok, "klima")

    @app.get("/setup/daikin/login")
    def daikin_login(request: Request):
        import daikin as dk
        state = secrets.token_urlsafe(16)
        dk.PENDING_STATES[state] = time.time()
        return RedirectResponse(dk.authorize_url(state), status_code=303)

    # ---------------------------------------------------------------- Hausgeräte (Home Connect)
    @app.get("/setup/geraete")
    def geraete(request: Request):
        tok, csrf = request.state.tok, request.state.csrf
        import homeconnect as hc
        c = hub_config.load()["homeconnect"]
        steps = """<ol class=muted style="padding-left:18px">
          <li>Auf <a style="color:var(--sun)" href="https://developer.home-connect.com" target=_blank>developer.home-connect.com</a> registrieren (gleiche E-Mail wie in der Home-Connect-App).</li>
          <li>„Register Application“: OAuth Flow <b>Device Flow</b>, Home Connect User Account for Testing = deine E-Mail.</li>
          <li>Die Client-ID hier eintragen und „Mit Home Connect anmelden“.</li></ol>"""
        form = _form("/setup/save/hc", _field("client_id", "Client-ID", c["client_id"]), csrf)
        st = hc.WEB_LOGIN
        status = ""
        if st.get("status") == "waiting":
            status = (f'<meta http-equiv=refresh content=5><div class=flash>Öffne <a style="color:var(--sun)" target=_blank href="{E(st["url"])}">{E(st["url"])}</a> '
                      f'und bestätige mit Code <b>{E(st["code"])}</b>. Diese Seite aktualisiert sich selbst.</div>')
        elif st.get("status") == "ok":
            status = '<div class=flash>✓ Home Connect angemeldet.</div>'
        elif st.get("status") == "error":
            status = f'<div class="flash err">Anmeldung fehlgeschlagen: {E(st.get("error", ""))}</div>'
        login = _form("/setup/hc/login", "", csrf, "Mit Home Connect anmelden") if c["client_id"] else ""
        ready = '<p class=ok>✓ angemeldet</p>' if CTX["homeconnect"].auth.ready else ""
        return _page("Hausgeräte", _flash(tok) + f'<div class=card><h2>Bosch / Siemens Home Connect</h2>{steps}{form}{status}{login}{ready}</div>'
                     + _miele_card(csrf) + _lg_card(csrf) + _roborock_card(csrf) + _mammotion_card(csrf), "geraete", csrf)

    def _lg_card(csrf):
        lg = CTX.get("lg")
        if lg is None:
            return ""
        c = hub_config.get("lgthinq") or {}
        steps = ('<ol class=muted style="padding-left:18px">'
                 '<li>Waschmaschine/Trockner in der <b>LG ThinQ App</b> mit dem WLAN verbinden.</li>'
                 '<li>Auf <a style="color:var(--sun)" href="https://connect-pat.lgthinq.com" target=_blank>connect-pat.lgthinq.com</a> '
                 'mit deinem LG-Konto anmelden → „Create token“ (alle Rechte zum Lesen anhaken) → Token kopieren.</li>'
                 '<li>Hier einfügen und speichern. Das LG-Passwort braucht der Hub nicht.</li></ol>')
        form = _form("/setup/lg/save",
                     '<div class=row><div><label>Personal Access Token</label><input name=pat type=password autocomplete=off '
                     f'placeholder="{"gespeichert – leer lassen = unverändert" if c.get("pat") else ""}"></div><div>'
                     + _field("country", "Land (DE, AT, BR …)", c.get("country") or "DE") + '</div></div>', csrf, "Speichern & testen")
        devs = "".join(f'<li>{E(a["name"])} – {E(a["stateText"])}</li>' for a in lg.list())
        ok = (f'<p class=ok>✓ verbunden</p><ul class=muted>{devs}</ul>' if lg.configured and not lg.error
              else (f'<p class=bad>{E(lg.error)}</p>' if lg.error else ""))
        return f'<div class=card><h2>LG ThinQ</h2>{steps}{form}{ok}</div>'

    @app.post("/setup/lg/save")
    async def lg_save(request: Request):
        import asyncio
        f = await request.form()
        ch = {"country": (f.get("country") or "DE").strip().upper()[:2]}
        if (f.get("pat") or "").strip():
            ch["pat"] = f.get("pat").strip()
        hub_config.update({"lgthinq": ch})
        try:
            devs = await asyncio.to_thread(CTX["lg"].test)
            return _done(request.state.tok, "geraete", True, f"LG ThinQ verbunden – {len(devs)} Gerät(e): " + ", ".join(d["name"] for d in devs))
        except Exception as e:
            CTX["lg"].error = str(e)[:160]
            return _done(request.state.tok, "geraete", False, f"LG ThinQ: {e}")

    def _miele_card(csrf):
        m = CTX.get("miele")
        if m is None:
            return ""
        import miele as mi
        c = hub_config.get("miele") or {}
        steps = ('<ol class=muted style="padding-left:18px">'
                 '<li>Auf <a style="color:var(--sun)" href="https://developer.miele.com" target=_blank>developer.miele.com</a> '
                 'mit deinem Miele-Konto anmelden und „Get involved“ → eine App registrieren.</li>'
                 f'<li>Als Redirect-URI genau diese Adresse eintragen: <code>{E(mi.redirect_uri())}</code></li>'
                 '<li>Client-ID und Client-Secret hier eintragen, speichern, dann „Mit Miele verbinden“ – '
                 'die Anmeldung bei Miele machst du selbst im Browser.</li></ol>')
        form = _form("/setup/miele/save",
                     '<div class=row><div>' + _field("client_id", "Client-ID", c.get("client_id", ""))
                     + '</div><div><label>Client-Secret</label><input name=client_secret type=password autocomplete=new-password '
                       f'placeholder="{"gespeichert – leer lassen = unverändert" if c.get("client_secret") else ""}"></div></div>'
                     + _field("redirect_uri", "Redirect-URI (nur ändern, wenn nötig)", c.get("redirect_uri", ""),
                              placeholder=mi.redirect_uri()), csrf)
        if m.auth.ready:
            devs = "".join(f'<li>{E(a["name"])} – {E(a.get("stateText") or "")}</li>' for a in m.list())
            status = (f'<p>Status: <span class=ok>verbunden</span></p>' + (f'<ul>{devs}</ul>' if devs else '<p class=muted>Suche Geräte …</p>')
                      + _form("/setup/miele/logout", "", csrf, "Miele trennen").replace("<button>", "<button class=btn2>"))
        else:
            status = (f'<p><a class=btn href="/setup/miele/login">Mit Miele verbinden</a></p>' if c.get("client_id") and c.get("client_secret") else "")
        err = f'<p class=bad>{E(m.error)}</p>' if m.error else ""
        return f'<div class=card><h2>Miele@home</h2>{steps}{form}{status}{err}</div>'

    @app.post("/setup/miele/save")
    async def miele_save(request: Request):
        f = await request.form()
        cur = hub_config.get("miele") or {}
        new = {"client_id": (f.get("client_id") or "").strip(),
               "client_secret": (f.get("client_secret") or "").strip() or cur.get("client_secret", ""),
               "redirect_uri": (f.get("redirect_uri") or "").strip()}
        hub_config.update({"miele": new})
        return _done(request.state.tok, "geraete", True, "Miele-Zugang gespeichert.")

    @app.get("/setup/miele/login")
    def miele_login(request: Request):
        try:
            return RedirectResponse(CTX["miele"].auth.login_url(), status_code=303)
        except Exception as e:
            return _done(request.state.tok, "geraete", False, str(e))

    @app.post("/setup/miele/logout")
    def miele_logout(request: Request):
        CTX["miele"].auth.logout()
        return _done(request.state.tok, "geraete", True, "Miele getrennt – Tokens gelöscht.")

    def _mammotion_card(csrf):
        m = CTX.get("mower")
        if m is None:
            return ""
        intro = ('<p class=muted>Luba/Yuka-Mähroboter steuern. Mammotion hat keine lokale Schnittstelle – es geht über die '
                 'Mammotion-Cloud mit E-Mail und Passwort. <b>Empfehlung:</b> in der Mammotion-App ein zweites Konto anlegen '
                 'und den Mäher damit teilen. Die Zugangsdaten liegen nur auf dem Hub (Datei nur für '
                 'den Hub lesbar) und erscheinen nie im Protokoll. Am besten im Heimnetz eingeben.</p>')
        if m.configured:
            lst = m.list()
            devs = "".join(f'<li>{E(d.get("name") or d["id"])} – {E(d.get("stateText") or "")}'
                           f'{" · " + str(d.get("battery")) + " %" if d.get("battery") is not None else ""}</li>'
                           for d in lst["devices"])
            body = (f'<p>Status: <span class=ok>angemeldet</span> als <code>{E(m.state.get("email", ""))}</code></p>'
                    + (f'<ul>{devs}</ul>' if devs else f'<p class=muted>{E(lst.get("error") or "Suche Mähroboter …")}</p>')
                    + _form("/setup/mammotion/rain",
                            f'<label><input type=checkbox name=on value=1 {"checked" if lst["rainGuard"] else ""}> '
                            'Bei Regen in den nächsten 30 Minuten zurück zur Station (Regen-Vorhersage des Hubs)</label>', csrf)
                    + _form("/setup/mammotion/logout", "", csrf, "Mammotion abmelden").replace("<button>", "<button class=btn2>"))
        else:
            # eigene Feldnamen + autocomplete aus: Safari füllt hier sonst das gespeicherte Hub-Passwort ein
            body = _form("/setup/mammotion/login",
                         '<div class=row><div><label>E-Mail oder Mammotion-ID (Profil → Kontosicherheit)</label>'
                         '<input name=mm_account type=text autocomplete=off autocapitalize=off spellcheck=false></div>'
                         '<div><label>Mammotion-Passwort (nicht das Hub-Passwort)</label>'
                         '<input name=mm_secret type=password autocomplete=new-password></div></div>'
                         '<p class=muted style="font-size:12px">Passwort bitte selbst eintippen – der Browser schlägt hier '
                         'evtl. das gespeicherte Hub-Passwort vor. Klappt die E-Mail nicht, die Mammotion-ID (Zahl) versuchen. '
                         'Achtung: mit dem Hauptkonto meldet Mammotion dich in der Handy-App ab – daher besser ein zweites Konto.</p>', csrf, "Anmelden")
        err = f'<p class=bad>{E(m.error)}</p>' if m.error and m.configured else ""
        return f'<div class=card><h2>Mammotion Mähroboter</h2>{intro}{body}{err}</div>'

    @app.post("/setup/mammotion/login")
    async def mammotion_login(request: Request):
        f = await request.form()
        account = (f.get("mm_account") or f.get("email") or "").strip()
        secret = (f.get("mm_secret") or f.get("password") or "").rstrip("\r\n")
        if secret and people.check_setup_password(secret):
            return _done(request.state.tok, "geraete", False,
                         "Das war das Hub-Passwort (vom Browser automatisch eingefüllt) – bitte das Mammotion-Passwort eintippen.")
        if secret != secret.strip():
            return _done(request.state.tok, "geraete", False, "Das Passwort beginnt oder endet mit einem Leerzeichen – bitte prüfen.")
        try:
            await asyncio.to_thread(CTX["mower"].login, account, secret)
        except Exception as e:
            return _done(request.state.tok, "geraete", False, f"Anmeldung fehlgeschlagen: {e}")
        return _done(request.state.tok, "geraete", True, "Mammotion angemeldet.")

    @app.post("/setup/mammotion/logout")
    def mammotion_logout(request: Request):
        CTX["mower"].logout()
        return _done(request.state.tok, "geraete", True, "Mammotion abgemeldet – Zugangsdaten gelöscht.")

    @app.post("/setup/mammotion/rain")
    async def mammotion_rain(request: Request):
        f = await request.form()
        CTX["mower"].set_rain_guard(bool(f.get("on")))
        return _done(request.state.tok, "geraete")

    def _roborock_card(csrf):
        v = CTX.get("vacuum")
        if v is None:
            return ""
        intro = ('<p class=muted>Saugroboter mit Station steuern (Status, Räume, Station, Mitteilungen). Anmeldung mit der E-Mail '
                 'deiner Roborock-App – Roborock schickt dir einen Code per Mail. Kein Passwort nötig; gespeichert wird nur das '
                 'Anmelde-Token, und zwar nur auf dem Hub.</p>')
        if v.configured:
            lst = v.list()
            devs = "".join(f'<li>{E(d.get("name") or d["id"])} – {E(d.get("stateText") or "")}'
                           f'{" · " + str(d.get("battery")) + " %" if d.get("battery") is not None else ""}'
                           f'{" · lokal" if d.get("local") else ""}</li>' for d in lst["devices"])
            body = (f'<p>Status: <span class=ok>angemeldet</span> als <code>{E(v.state.get("email", ""))}</code></p>'
                    + (f'<ul>{devs}</ul>' if devs else f'<p class=muted>{E(lst.get("error") or "Suche Geräte …")}</p>')
                    + _form("/setup/roborock/auto",
                            f'<label><input type=checkbox name=on value=1 {"checked" if lst["autoAway"] else ""}> '
                            'Saugen, wenn alle weg sind (höchstens 1× am Tag, 8–20 Uhr, Akku ≥ 50 %)</label>', csrf)
                    + _form("/setup/roborock/logout", "", csrf, "Roborock abmelden").replace("<button>", "<button class=btn2>"))
        else:
            body = (_form("/setup/roborock/code", _field("email", "E-Mail der Roborock-App", v.state.get("email", ""), "email"), csrf, "Code anfordern")
                    + _form("/setup/roborock/login", _field("code", "Code aus der E-Mail", "", placeholder="123456"), csrf, "Anmelden"))
        err = f'<p class=bad>{E(v.error)}</p>' if v.error and v.configured else ""
        return f'<div class=card><h2>Roborock Saugroboter</h2>{intro}{body}{err}</div>'

    def _kobold_card(csrf):
        v = CTX.get("kobold")
        if v is None:
            return ""
        intro = ('<p class=muted>Vorwerk-Kobold-Saugroboter VR7 (MyKobold-App) steuern: Status live, Start/Pause, Station, Finden, '
                 'Räume aus der MyKobold-Karte. Anmeldung mit der E-Mail deiner MyKobold-App – Vorwerk schickt dir einen Code '
                 'per Mail. Kein Passwort nötig; gespeichert wird nur das Anmelde-Token, und zwar nur auf dem Hub.</p>')
        if v.configured:
            lst = v.list()
            devs = "".join(f'<li>{E(d.get("name") or d["id"])} – {E(d.get("stateText") or "")}'
                           f'{" · " + str(d.get("battery")) + " %" if d.get("battery") is not None else ""}'
                           f'{" · " + str(len(d.get("rooms") or [])) + " Zonen" if d.get("rooms") else ""}</li>'
                           for d in lst["devices"])
            body = (f'<p>Status: <span class=ok>angemeldet</span> als <code>{E(v.state.get("email", ""))}</code></p>'
                    + (f'<ul>{devs}</ul>' if devs else f'<p class=muted>{E(lst.get("error") or "Suche Geräte …")}</p>')
                    + _form("/setup/kobold/auto",
                            f'<label><input type=checkbox name=on value=1 {"checked" if lst["autoAway"] else ""}> '
                            'Saugen, wenn alle weg sind (höchstens 1× am Tag, 8–20 Uhr, Akku ≥ 50 %)</label>', csrf)
                    + _form("/setup/kobold/logout", "", csrf, "Vorwerk abmelden").replace("<button>", "<button class=btn2>"))
        else:
            body = (_form("/setup/kobold/code", _field("email", "E-Mail der MyKobold-App", v.state.get("email", ""), "email"), csrf, "Code anfordern")
                    + _form("/setup/kobold/login", _field("code", "Code aus der E-Mail", "", placeholder="123456"), csrf, "Anmelden"))
        err = f'<p class=bad>{E(v.error)}</p>' if v.error and v.configured else ""
        return f'<div class=card><h2>Vorwerk Kobold Saugroboter</h2>{intro}{body}{err}</div>'

    @app.post("/setup/kobold/code")
    async def kobold_code(request: Request):
        f = await request.form()
        try:
            await asyncio.to_thread(CTX["kobold"].request_code, f.get("email") or "")
        except Exception as e:
            return _done(request.state.tok, "geraete", False, f"Code anfordern fehlgeschlagen: {e}")
        return _done(request.state.tok, "geraete", True, "Code ist unterwegs – bitte im Postfach nachsehen und unten eingeben.")

    @app.post("/setup/kobold/login")
    async def kobold_login(request: Request):
        f = await request.form()
        try:
            await asyncio.to_thread(CTX["kobold"].login, f.get("code") or "")
        except Exception as e:
            return _done(request.state.tok, "geraete", False, f"Anmeldung fehlgeschlagen: {e}")
        return _done(request.state.tok, "geraete", True, "Vorwerk angemeldet.")

    @app.post("/setup/kobold/logout")
    def kobold_logout(request: Request):
        CTX["kobold"].logout()
        return _done(request.state.tok, "geraete", True, "Vorwerk abgemeldet – Token und Schlüssel gelöscht.")

    @app.post("/setup/kobold/auto")
    async def kobold_auto(request: Request):
        f = await request.form()
        CTX["kobold"].set_auto_away(bool(f.get("on")))
        return _done(request.state.tok, "geraete")

    @app.post("/setup/roborock/code")
    async def roborock_code(request: Request):
        f = await request.form()
        try:
            await asyncio.to_thread(CTX["vacuum"].request_code, f.get("email") or "")
        except Exception as e:
            return _done(request.state.tok, "geraete", False, f"Code anfordern fehlgeschlagen: {e}")
        return _done(request.state.tok, "geraete", True, "Code ist unterwegs – bitte im Postfach nachsehen und unten eingeben.")

    @app.post("/setup/roborock/login")
    async def roborock_login(request: Request):
        f = await request.form()
        try:
            await asyncio.to_thread(CTX["vacuum"].login, f.get("code") or "")
        except Exception as e:
            return _done(request.state.tok, "geraete", False, f"Anmeldung fehlgeschlagen: {e}")
        return _done(request.state.tok, "geraete", True, "Roborock angemeldet.")

    @app.post("/setup/roborock/logout")
    def roborock_logout(request: Request):
        CTX["vacuum"].logout()
        return _done(request.state.tok, "geraete", True, "Roborock abgemeldet – Token und Schlüssel gelöscht.")

    @app.post("/setup/roborock/auto")
    async def roborock_auto(request: Request):
        f = await request.form()
        CTX["vacuum"].set_auto_away(bool(f.get("on")))
        return _done(request.state.tok, "geraete")

    @app.post("/setup/save/hc")
    async def save_hc(request: Request):
        f = await request.form()
        hub_config.update({"homeconnect": {"client_id": (f.get("client_id") or "").strip()}})
        return _done(request.state.tok, "geraete")

    @app.post("/setup/hc/login")
    def hc_login(request: Request):
        import homeconnect as hc
        try:
            hc.start_web_login()
        except Exception as e:
            return _done(request.state.tok, "geraete", False, str(e))
        return RedirectResponse("/setup/geraete", status_code=303)

    # ---------------------------------------------------------------- Fernzugriff
    @app.get("/setup/fern")
    def fern(request: Request):
        tok, csrf = request.state.tok, request.state.csrf
        c = hub_config.load()["remote"]
        rc, out = _hubctl("ts-status", timeout=10)
        try:
            ts = json.loads(out)
        except ValueError:
            ts = {"installed": False, "error": out}
        if not ts.get("installed", True) or rc == 127:
            ts_html = _form("/setup/ts/install", "<p>Tailscale ist noch nicht installiert.</p>", csrf, "Tailscale installieren")
        elif ts.get("BackendState") != "Running":
            ts_html = _form("/setup/ts/login", "<p>Tailscale ist installiert, aber noch nicht angemeldet.</p>", csrf, "Bei Tailscale anmelden")
        else:
            dns = (ts.get("Self", {}).get("DNSName") or "").rstrip(".")
            on = c.get("mode") == "tailscale" and c.get("url")
            ts_html = (f'<p>Angemeldet als <code>{E(dns)}</code></p>'
                       + (f'<p class=ok>✓ Öffentlich erreichbar: <code>{E(c["url"])}</code></p>' + _form("/setup/ts/funnel-off", "", csrf, "Fernzugriff ausschalten")
                          if on else _form("/setup/ts/funnel-on", "<p>Jetzt den Fernzugriff einschalten (Tailscale Funnel).</p>", csrf, "Fernzugriff einschalten")))
        custom = _form("/setup/save/remote", _field("url", "Eigene https-Adresse (z. B. mit MyFRITZ + eigenem Zertifikat)", c["url"] if c.get("mode") == "custom" else "",
                                                     placeholder="https://home.example.de"), csrf)
        body = (_flash(tok) + f"""<div class=card><h2>Tailscale (empfohlen)</h2><p class=muted>Damit erreicht die App dein Zuhause auch unterwegs –
        ohne Router-Einstellungen. Du brauchst ein kostenloses Tailscale-Konto. Beim ersten Einschalten fragt Tailscale
        evtl. im Browser, ob HTTPS und „Funnel“ erlaubt werden sollen – einfach bestätigen.</p>{ts_html}</div>
        <div class=card><h2>Eigene Adresse</h2><p class=muted>Nur falls du den Zugang schon selbst eingerichtet hast.</p>{custom}</div>""")
        return _page("Fernzugriff", body, "fern", csrf)

    @app.post("/setup/ts/install")
    def ts_install(request: Request):
        rc, out = _hubctl("ts-install", timeout=300)
        return _done(request.state.tok, "fern", rc == 0, "Tailscale installiert." if rc == 0 else out[-300:])

    @app.post("/setup/ts/login")
    def ts_login(request: Request):
        name = "".join(ch for ch in (hub_config.get("home_name") or "home").lower().replace(" ", "-") if ch.isalnum() or ch == "-")[:30] or "home"
        rc, out = _hubctl("ts-login", name + "-hub", timeout=30)
        if rc == 0 and out.startswith("https://"):
            return _page("Fernzugriff", f'<div class=card><p>Melde den Hub bei Tailscale an:</p><p><a class=btn target=_blank href="{E(out)}">Anmeldeseite öffnen</a></p>'
                         '<p class=muted>Danach hier zurückkommen:</p><a class="btn btn2" href="/setup/fern">Weiter</a></div>', "fern")
        return _done(request.state.tok, "fern", rc == 0, "Bereits angemeldet." if out == "already" else out[-300:])

    @app.post("/setup/ts/funnel-on")
    def funnel_on(request: Request):
        rc, out = _hubctl("funnel-on", timeout=40)
        link = next((w for w in out.split() if w.startswith("https://login.tailscale.com")), None)
        if link:
            return _page("Fernzugriff", f'<div class=card><p>Tailscale muss HTTPS/Funnel für deinen Hub einmal erlauben:</p>'
                         f'<a class=btn target=_blank href="{E(link)}">Bei Tailscale erlauben</a><p class=muted>Danach erneut „Fernzugriff einschalten“.</p>'
                         '<a class="btn btn2" href="/setup/fern">Zurück</a></div>', "fern")
        _, st = _hubctl("ts-status", timeout=10)
        try:
            dns = (json.loads(st).get("Self", {}).get("DNSName") or "").rstrip(".")
        except ValueError:
            dns = ""
        if rc != 0 or not dns:
            return _done(request.state.tok, "fern", False, out[-300:] or "Funnel ließ sich nicht einschalten")
        hub_config.update({"remote": {"mode": "tailscale", "url": f"https://{dns}"}})
        return _done(request.state.tok, "fern", True, f"Fernzugriff an: https://{dns} (kann bis zu 10 Minuten dauern, bis die Adresse überall bekannt ist)")

    @app.post("/setup/ts/funnel-off")
    def funnel_off(request: Request):
        _hubctl("funnel-off", timeout=20)
        hub_config.update({"remote": {"mode": "", "url": ""}})
        return _done(request.state.tok, "fern", True, "Fernzugriff ausgeschaltet.")

    @app.post("/setup/save/remote")
    async def save_remote(request: Request):
        f = await request.form()
        url = (f.get("url") or "").strip().rstrip("/")
        if url and not url.startswith("https://"):
            return _done(request.state.tok, "fern", False, "Die Adresse muss mit https:// beginnen.")
        hub_config.update({"remote": {"mode": "custom" if url else "", "url": url}})
        return _done(request.state.tok, "fern")

    # ---------------------------------------------------------------- Personen
    @app.get("/setup/personen")
    def personen(request: Request):
        tok, csrf = request.state.tok, request.state.csrf
        role_names = {"owner": "Besitzer", "full": "Vollzugriff", "guest": "Gast"}
        rows = ""
        for p in people.list_people():
            seen = time.strftime("%d.%m. %H:%M", time.localtime(p["last_seen"])) if p.get("last_seen") else "noch nie"
            rows += (f'<tr><td>{E(p["name"])}</td><td><span class=pill>{role_names.get(p["role"], p["role"])}</span></td><td class=muted>{seen}</td>'
                     f'<td style="text-align:right">{_form("/setup/people/remove", f"<input type=hidden name=pid value={E(p["id"])}>", csrf, "Entfernen").replace("<button>", "<button class=danger>")}</td></tr>')
        invite = ""
        if tok in LAST_INVITE:
            name, link = LAST_INVITE[tok]
            invite = (f'<div class=card><h2>Einladung für {E(name)}</h2><div class=qr>{_qr_svg(link)}</div>'
                      f'<p class=muted>Mit der iPhone-Kamera scannen – die App öffnet sich und verbindet sich. Der Code gilt 48 Stunden und nur einmal.</p>'
                      f'<p><code>{E(link)}</code></p></div>')
        form = _form("/setup/people/invite", '<div class=row><div>' + _field("name", "Name", "", placeholder="z. B. Laura") + '</div><div><label>Rolle</label>'
                     '<select name=role><option value=full>Vollzugriff</option><option value=guest>Gast (Licht, Rollläden, Musik)</option>'
                     '<option value=owner>Besitzer</option></select></div></div>', csrf, "Einladen")
        body = (_flash(tok) + invite + f'<div class=card><h2>Personen</h2><table>{rows}</table></div>'
                f'<div class=card><h2>Jemanden einladen</h2>{form}<p class=muted style="font-size:12px">Gäste sehen keine Tore/Türen und können Heizung und Klima nicht verstellen.</p></div>')
        return _page("Personen", body, "personen", csrf)

    @app.post("/setup/people/invite")
    async def people_invite(request: Request):
        f = await request.form()
        name = (f.get("name") or "").strip()[:40] or "Gast"
        role = f.get("role") if f.get("role") in people.ROLES else "guest"
        code, _ = people.create_invite(name, role)
        LAST_INVITE[request.state.tok] = (name, CTX["invite_link"](code))
        return RedirectResponse("/setup/personen", status_code=303)

    @app.post("/setup/people/remove")
    async def people_remove(request: Request):
        f = await request.form()
        pid = f.get("pid", "")
        owners = [p for p in people.list_people() if p["role"] == "owner"]
        if len(owners) == 1 and owners[0]["id"] == pid:
            return _done(request.state.tok, "personen", False, "Der letzte Besitzer kann nicht entfernt werden.")
        people.remove(pid)
        return _done(request.state.tok, "personen", True, "Entfernt – der Schlüssel dieser Person gilt ab sofort nicht mehr.")

    # ---------------------------------------------------------------- System
    @app.get("/setup/system")
    def system(request: Request):
        tok, csrf = request.state.tok, request.state.csrf
        u = CTX.get("updater")()
        latest = u.available() if u else None
        last = u.last_result() if u else None
        mode = hub_config.get("update.mode") or "ask"
        opts = "".join(f'<option value="{v}" {"selected" if mode == v else ""}>{t}</option>'
                       for v, t in (("ask", "Nur mit Rückfrage (Mitteilung, dann in der App bestätigen)"),
                                    ("auto", "Automatisch nachts (3–5 Uhr)")))
        upd = (f'<p>Installiert: <b>{E(CTX["version"])}</b>' + (f' · Verfügbar: <b>{E(latest)}</b> (signiert)' if latest else " · aktuell") + "</p>"
               + (f'<p class=muted>Letztes Update: {E(last.get("from", ""))} → {E(last.get("to", ""))}: {E(last.get("result", ""))}</p>' if last else "")
               + '<p class=muted>Nur signierte Pakete werden installiert. Vorher wird gesichert; startet die neue Version nicht sauber, '
                 'geht der Hub automatisch auf die alte zurück.</p>'
               + _form("/setup/system/updatemode", f'<label>Updates</label><select name=mode>{opts}</select>', csrf)
               + (_form("/setup/system/update", "", csrf, f"Jetzt auf {latest} aktualisieren") if latest
                  else _form("/setup/system/updatecheck", "", csrf, "Jetzt nach Updates suchen")))
        pw = _form("/setup/system/password", _field("pw", "Neues Hub-Passwort", "", "password") + _field("pw2", "Wiederholen", "", "password"), csrf, "Passwort ändern")
        backup = ('<p class=muted>Enthält alles für eine Neuinstallation: Einstellungen, Zugangsdaten, Personen, Szenen, '
                  'LUXOR-Projekt, Daikin/Home-Connect-Anmeldung, evcc und Caddy. <b>Wie ein Schlüssel behandeln</b> – nur privat speichern.</p>'
                  '<a class=btn href="/setup/system/backup">Sicherung herunterladen</a>'
                  + _form("/setup/system/restore", '<label>Sicherung einspielen</label><input type=file name=backup accept=".tgz,.gz,application/gzip">',
                          csrf, "Einspielen", "multipart/form-data").replace("<button>", "<button class=btn2>"))
        dcfg = hub_config.get("drive_backup") or {}
        connected = os.path.exists(os.path.join(hub_config.DATA_DIR, "rclone.conf"))
        last = dcfg.get("last") or "noch nie"
        drive = ('<p class=muted>Der Hub lädt jede Nacht um 3:30 eine Sicherung in deinen Google-Drive-Ordner '
                 '(ältere als 120 Tage werden gelöscht). So ist alles sicher, auch wenn Pi oder SD-Karte kaputtgehen.</p>')
        if connected:
            drive += (f'<p>Status: <span class=ok>verbunden</span> · Ordner <code>{E(dcfg.get("folder", "Hub-Sicherung"))}</code>'
                      f' · letzte Sicherung: <b>{E(last)}</b></p>'
                      + _form("/setup/drive/run", "", csrf, "Jetzt nach Google Drive sichern")
                      + _form("/setup/drive/disconnect", "", csrf, "Trennen").replace("<button>", "<button class=btn2>"))
        else:
            drive += ('<ol class=muted style="padding-left:18px;line-height:1.7">'
                      '<li>Am Mac im Terminal einmalig: <code>brew install rclone</code> '
                      '(ohne Homebrew: <a style="color:var(--sun)" href="https://rclone.org/downloads/" target=_blank>rclone.org/downloads</a>)</li>'
                      '<li>Dann: <code>rclone authorize "drive"</code> – es öffnet sich Google, mit deinem Konto anmelden und erlauben.</li>'
                      '<li>Im Terminal erscheint ein Text, der mit <code>{"access_token"</code> beginnt – komplett kopieren und hier einfügen:</li></ol>'
                      + _form("/setup/drive/connect",
                              '<label>Token von rclone</label><textarea name=token rows=4 style="width:100%" placeholder=\'{"access_token":"…"}\'></textarea>'
                              + _field("folder", "Ordner in Google Drive", "Hub-Sicherung"),
                              csrf, "Google Drive verbinden"))
        pcfg = hub_config.get("push") or {}
        push_ok = bool(pcfg.get("key_id") and pcfg.get("team_id") and os.path.exists(os.path.join(hub_config.DATA_DIR, "apns.p8")))
        pushcard = ('<p class=muted>Damit der Hub Mitteilungen aufs iPhone schicken kann (Wäsche fertig, Auto geladen, Wochenbericht, '
                    'Auto-Start) – auch wenn die App geschlossen ist. Einmalig im Apple-Developer-Konto unter '
                    '<i>Certificates, Identifiers &amp; Profiles → Keys → +</i> einen Schlüssel mit „Apple Push Notifications service (APNs)“ '
                    'anlegen und die .p8-Datei hier hochladen. Der Schlüssel bleibt nur auf dem Hub.</p>'
                    + (f'<p>Status: <span class=ok>eingerichtet</span> · Key-ID <code>{E(pcfg.get("key_id", ""))}</code></p>' if push_ok else '')
                    + _form("/setup/push/key",
                            '<div class=row><div>' + _field("key_id", "Key-ID (10 Zeichen)", pcfg.get("key_id", ""), placeholder="ABC123DEFG")
                            + '</div><div>' + _field("team_id", "Team-ID", pcfg.get("team_id", ""), placeholder="ABCDE12345")
                            + '</div></div><label>APNs-Schlüssel (.p8)</label><input type=file name=p8 accept=".p8">',
                            csrf, "Speichern", "multipart/form-data")
                    + (_form("/setup/push/test", "", csrf, "Test-Mitteilung an alle Geräte").replace("<button>", "<button class=btn2>") if push_ok else ""))
        body = (_flash(tok) + f'<div class=card><h2>Mitteilungen (Apple Push)</h2>{pushcard}</div>'
                f'<div class=card><h2>Sicherung in Google Drive</h2>{drive}</div>'
                f'<div class=card><h2>Sicherung</h2>{backup}</div>'
                f'<div class=card><h2>Update</h2>{upd}</div><div class=card><h2>Hub-Passwort</h2>{pw}</div>'
                f'<div class=card><h2>Fehlersuche</h2><a class="btn btn2" href="/setup/system/logs">Protokoll anzeigen</a> '
                f'{_form("/setup/system/restart", "", csrf, "Hub neu starten").replace("<button>", "<button class=btn2>")}</div>')
        return _page("System", body, "system", csrf)

    @app.post("/setup/push/key")
    async def push_key(request: Request):
        f = await request.form()
        key_id = (f.get("key_id") or "").strip().upper()
        team_id = (f.get("team_id") or "").strip().upper()
        if not (len(key_id) == 10 and key_id.isalnum() and len(team_id) == 10 and team_id.isalnum()):
            return _done(request.state.tok, "system", False, "Key-ID und Team-ID haben je 10 Zeichen (Buchstaben/Ziffern).")
        up = f.get("p8")
        if up is not None and getattr(up, "filename", ""):
            data = await up.read()
            if b"BEGIN PRIVATE KEY" not in data or len(data) > 4096:
                return _done(request.state.tok, "system", False, "Das ist keine APNs-.p8-Datei.")
            path = os.path.join(hub_config.DATA_DIR, "apns.p8")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
        elif not os.path.exists(os.path.join(hub_config.DATA_DIR, "apns.p8")):
            return _done(request.state.tok, "system", False, "Bitte die .p8-Datei auswählen.")
        hub_config.update({"push": {"key_id": key_id, "team_id": team_id}})
        return _done(request.state.tok, "system", True, "Mitteilungen eingerichtet. In der App unter Einstellungen → Mitteilungen einschalten.")

    @app.post("/setup/push/test")
    def push_test(request: Request):
        n = CTX["push"].send("smart", "Test vom Hub", "Mitteilungen funktionieren.") if CTX.get("push") else 0
        return _done(request.state.tok, "system", bool(n), f"An {n} Gerät(e) geschickt." if n else "Noch kein iPhone angemeldet (App öffnen → Einstellungen → Mitteilungen).")

    @app.get("/setup/system/backup")
    def do_backup(request: Request):
        rc, data, err = _hubctl_bytes("backup")
        if rc != 0 or len(data) < 100:
            return _done(request.state.tok, "system", False, f"Sicherung fehlgeschlagen: {err[-200:] or rc}")
        name = "".join(ch for ch in (hub_config.get("home_name") or "hub") if ch.isalnum()) or "hub"
        fn = f"hub-sicherung-{name}-{time.strftime('%Y-%m-%d')}.tgz"
        return Response(data, media_type="application/gzip",
                        headers={"Content-Disposition": f'attachment; filename="{fn}"', "Cache-Control": "no-store"})

    @app.post("/setup/system/restore")
    async def do_restore(request: Request):
        ok, msg = await _restore_upload(request)
        return _done(request.state.tok, "system", ok, msg + (" – der Hub startet neu." if ok else ""))

    @app.post("/setup/drive/connect")
    async def drive_connect(request: Request):
        f = await request.form()
        token = (f.get("token") or "").strip()
        # rclone gibt manchmal Text drumherum aus – nur das JSON nehmen
        if "{" in token:
            token = token[token.index("{"):token.rindex("}") + 1]
        try:
            t = json.loads(token)
            assert t.get("access_token") and t.get("refresh_token")
        except Exception:
            return _done(request.state.tok, "system", False, "Das ist kein gültiger Token – bitte die ganze Zeile {\"access_token\"…} kopieren.")
        folder = "".join(ch for ch in (f.get("folder") or "Hub-Sicherung") if ch.isalnum() or ch in " ._-")[:60] or "Hub-Sicherung"
        path = os.path.join(hub_config.DATA_DIR, "rclone.conf")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(f"[gdrive]\ntype = drive\nscope = drive\ntoken = {json.dumps(t, separators=(',', ':'))}\n")
        hub_config.update({"drive_backup": {"folder": folder}})
        rc, out = _hubctl("drive-backup", timeout=300)
        if rc == 0:
            hub_config.update({"drive_backup": {"last": time.strftime("%d.%m.%Y %H:%M")}})
            return _done(request.state.tok, "system", True, f"Verbunden – erste Sicherung liegt in Google Drive ({out[-80:]}).")
        return _done(request.state.tok, "system", False, f"Verbunden, aber das Hochladen klappte nicht: {out[-200:]}")

    @app.post("/setup/drive/run")
    def drive_run(request: Request):
        ok, msg = run_drive_backup()
        return _done(request.state.tok, "system", ok, msg)

    @app.post("/setup/drive/disconnect")
    def drive_disconnect(request: Request):
        try:
            os.remove(os.path.join(hub_config.DATA_DIR, "rclone.conf"))
        except OSError:
            pass
        return _done(request.state.tok, "system", True, "Google Drive getrennt.")

    @app.post("/setup/system/update")
    def do_update(request: Request):
        try:
            CTX["updater"]().install()
            return _done(request.state.tok, "system", True, "Update läuft – der Hub startet gleich neu. In einer Minute die Seite neu laden.")
        except Exception as e:
            return _done(request.state.tok, "system", False, f"Update nicht möglich: {e}")

    @app.post("/setup/system/updatecheck")
    def do_updatecheck(request: Request):
        c = CTX["updater"]().refresh()
        msg = f"Update {c.get('version')} verfügbar (signiert)." if c.get("available") else f"Kein neueres Paket ({c.get('reason') or 'aktuell'})."
        return _done(request.state.tok, "system", True, msg)

    @app.post("/setup/system/updatemode")
    async def do_updatemode(request: Request):
        f = await request.form()
        hub_config.update({"update": {"mode": "auto" if f.get("mode") == "auto" else "ask"}})
        return _done(request.state.tok, "system")

    @app.post("/setup/system/restart")
    def do_restart(request: Request):
        _hubctl("restart")
        return _done(request.state.tok, "system", True, "Der Hub startet neu – in 10 Sekunden die Seite neu laden.")

    @app.post("/setup/system/password")
    async def do_password(request: Request):
        f = await request.form()
        if len(f.get("pw", "")) < 8 or f.get("pw") != f.get("pw2"):
            return _done(request.state.tok, "system", False, "Passwort zu kurz oder nicht gleich.")
        people.set_setup_password(f.get("pw"))
        return _done(request.state.tok, "system", True, "Passwort geändert.")

    @app.get("/setup/system/logs")
    def logs(request: Request):
        _, out = _hubctl("logs", timeout=15)
        return _page("Protokoll", f'<div class=card><pre style="white-space:pre-wrap;font-size:12px">{E(out)}</pre></div>', "system")


# ====================================================================== evcc im Heimnetz finden
def _find_evcc():
    import concurrent.futures
    import socket
    cands = ["http://127.0.0.1:7070", "http://evcc.local:7070"]
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        base = ".".join(s.getsockname()[0].split(".")[:3])
        s.close()
        cands += [f"http://{base}.{i}:7070" for i in range(1, 255)]
    except OSError:
        pass

    def probe(u):
        try:
            r = requests.get(u + "/api/state", timeout=0.8)
            return u if r.ok and ("pvPower" in r.text or "loadpoints" in r.text) else None
        except requests.RequestException:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
        for res in ex.map(probe, cands):
            if res:
                return res
    return None


# ====================================================================== Nächtliche Sicherung nach Google Drive
def run_drive_backup():
    if not os.path.exists(os.path.join(hub_config.DATA_DIR, "rclone.conf")):
        return False, "Google Drive ist nicht verbunden."
    rc, out = _hubctl("drive-backup", timeout=600)
    if rc == 0:
        hub_config.update({"drive_backup": {"last": time.strftime("%d.%m.%Y %H:%M"), "last_day": time.strftime("%Y-%m-%d")}})
        return True, f"Gesichert: {out[-80:]}"
    print(f"[SICHERUNG] Google Drive fehlgeschlagen: {out[-200:]}", flush=True)
    return False, f"Fehlgeschlagen: {out[-200:]}"


def _nightly():
    import threading
    def loop():
        tried = None
        while True:
            now = time.localtime()
            today = time.strftime("%Y-%m-%d", now)
            # einmal pro Tag ab 3:30 – auch nachgeholt, wenn der Pi um 3:30 aus war (aber nicht bei jedem Neustart)
            done = (hub_config.get("drive_backup") or {}).get("last_day") == today
            if (now.tm_hour, now.tm_min) >= (3, 30) and not done and tried != today:
                tried = today
                if os.path.exists(os.path.join(hub_config.DATA_DIR, "rclone.conf")):
                    run_drive_backup()
            time.sleep(60)
    threading.Thread(target=loop, daemon=True).start()


_nightly()
