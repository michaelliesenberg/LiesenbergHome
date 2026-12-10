#!/usr/bin/env python3
"""Liesenberg Home Hub – der Haus-Server für den Raspberry Pi.

Die App spricht nur mit dem Hub. Der Hub spricht mit den Geräten:
  LUXORliving (Theben IP1) oder Home Assistant · evcc · Daikin Onecta · Home Connect · HomePods

App-API (Authorization: Bearer <persönlicher Schlüssel>):
  GET  /api/health                 – Lebenszeichen (ohne Schlüssel)
  POST /api/join                   – Einladungscode → persönlicher Schlüssel (ohne Schlüssel)
  GET  /api/me                     – wer bin ich, was darf ich, wie heißt das Zuhause
  GET  /api/home                   – Etagen → Räume → Geräte
  GET  /api/home/state?ids=a,b     – Zustand von Geräten
  POST /api/home/device/{id}       – Gerät schalten  {"on"|"level"|"position"|"move"|"step"|"target"|"trigger"}
  POST /api/home/central-off       – alle Lichter aus
  GET/PUT/DELETE /api/scenes, POST /api/scenes/{id}/run
  GET /api/heating/night · PUT /api/heating/night/{id} – Nachtabsenkung je Raum (Besitzer + Vollzugriff)
  GET  /api/energy · /api/producers (Wechselrichter: Spitzen) · /api/energy/history?date= · /api/energy/days · /api/energy/summary?period=&date= · /api/energy/plan · GET/POST/DELETE /api/smartstart (Geräte automatisch starten) · PUT /api/smartstart/{id}/need (Mindest-Sonne) ·
  GET/PUT /api/prices (Strompreise) und /api/energy/summary: Besitzer + Vollzugriff, nicht Gäste · /api/daikin · /api/appliances · /api/music …
  GET/POST/PUT/DELETE /api/people  – Personen & Einladungen (nur Besitzer)
  GET  /api/backup                 – komplette Sicherung als .tgz (nur Besitzer)
  GET  /api/hub/version · POST /api/hub/update – Version prüfen / aktualisieren (Update: Besitzer + Vollzugriff)
  GET  /api/doorbird · (Gesichtserkennung für den Push-Text: faces.py) · /api/doorbird/snapshot/{id} · /api/doorbird/live · POST /api/doorbird/test · POST /api/doorbird/chime/test – Türklingel (DoorBird) + Gong auf den HomePods
  GET  /api/water · POST /api/water/valve {"open"} · /api/water/vacation {"on"} · /api/water/regenerate · /api/water/salt {"kg"} – Enthärtung (JUDO)
  GET  /api/water/summary?period=day|month|year&date= · GET/PUT /api/water/prices (€/m³ Wasser, Abwasser, Grundgebühr/Jahr)
  POST /api/water/lock_ok – Verdacht „Leckageschutz hat abgesperrt“ verwerfen (ab 2.55)
  GET  /api/attention – „Aktion nötig“-Liste für die Startseite (attention.py, ab 2.55)
Einrichtung im Browser:  http://<hub>:8080/setup  (nur im Heimnetz)
"""
import json
import math
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse
from datetime import datetime, timezone

import requests
import urllib3
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel
from requests.adapters import HTTPAdapter
from urllib3.poolmanager import PoolManager

import hub_config
import people

hub_config.load()
hub_config.apply_env()                      # vor dem Import von daikin/homeconnect
people.migrate_legacy_token(hub_config.legacy_app_token())

import devices  # noqa: E402
import lxp      # noqa: E402

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = open(os.path.join(HERE, "VERSION")).read().strip() if os.path.exists(os.path.join(HERE, "VERSION")) else "dev"
PORT = int(os.environ.get("HUB_PORT", "8080"))


# ---------------------------------------------------------------- LUXORliving IP1
class _LegacyTLS(HTTPAdapter):
    """Das IP1 spricht nur alte TLS-Ciphers mit selbstsigniertem Zertifikat."""

    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
        self.poolmanager = PoolManager(*args, ssl_context=ctx, **kwargs)


class Luxor:
    """Verbindung zum IP1. Zugangsdaten kommen bei jedem Login frisch aus der Einrichtung."""

    def __init__(self):
        self.s = requests.Session()
        self.s.mount("https://", _LegacyTLS(pool_maxsize=8))
        self.token = None
        self.lock = threading.Lock()
        self.io = threading.RLock()          # das IP1 verträgt keine parallelen Anfragen
        self.id_style = None
        self.last_write = ""

    @property
    def host(self):
        return hub_config.get("luxor.host")

    def _login(self):
        if not self.host:
            raise RuntimeError("LUXORliving ist noch nicht eingerichtet")
        r = self.s.post(f"https://{self.host}/rest/login",
                        json={"username": hub_config.get("luxor.user") or "admin",
                              "password": hub_config.get("luxor.password") or ""},
                        verify=False, timeout=10)
        if r.status_code != 200 or "<html" in r.text:
            raise RuntimeError(f"LUXOR-Anmeldung fehlgeschlagen (HTTP {r.status_code})")
        self.token = r.text.strip().strip('"')

    def reset(self):
        with self.lock:
            self.token = None

    def _ensure(self):
        with self.lock:
            if not self.token:
                self._login()

    def _relogin(self):
        with self.lock:
            self._login()

    def get(self, dp: int):
        with self.io:
            self._ensure()
            for attempt in (1, 2):
                try:
                    r = self.s.get(f"https://{self.host}/rest/datapoints/{dp}",
                                   cookies={"user": self.token}, verify=False, timeout=5)
                except requests.RequestException:
                    r = None
                if r is not None and r.status_code == 200:
                    try:
                        data = r.json()
                    except ValueError:
                        data = None
                    if isinstance(data, dict):
                        return data.get("value")
                if attempt == 1:
                    self._relogin()
            return None

    def raw_get(self, path: str):
        with self.io:
            self._ensure()
            r = self.s.get(f"https://{self.host}{path}", cookies={"user": self.token}, verify=False, timeout=10)
            return r.status_code, r.text

    def set(self, dp: int, value):
        variants = [dp, str(dp)] if self.id_style is None else [dp if self.id_style == "int" else str(dp)]
        with self.io:
            self._ensure()
            for attempt in (1, 2):
                for ident in variants:
                    body = {"command": 3, "datapoints_values": [{"id": ident, "value": value}]}
                    r = self.s.put(f"https://{self.host}/rest/datapoints/values", json=body,
                                   cookies={"user": self.token}, verify=False, timeout=5)
                    self.last_write = f"HTTP {r.status_code}: {r.text[:200]}"
                    print(f"[LUXOR] write dp={ident!r} value={value!r} -> {self.last_write}", flush=True)
                    if 200 <= r.status_code < 300 and "error" not in r.text.lower():
                        self.id_style = "int" if isinstance(ident, int) else "str"
                        return True
                if attempt == 1:
                    self._relogin()
            return False


luxor = Luxor()
app = FastAPI(title="Liesenberg Home Hub", version=VERSION)


# ---------------------------------------------------------------- Geräte-Backend (LUXOR / Home Assistant / Demo)
_backend = {"key": None, "obj": None}


def home():
    """Aktives Backend laut Einrichtung (oder None)."""
    c = hub_config.load()
    kind = c.get("backend")
    key = (kind, c["homeassistant"]["url"], c["homeassistant"]["token"])
    if _backend["key"] != key:
        if kind == "luxor":
            obj = devices.LuxorBackend(luxor)
        elif kind == "homeassistant" and c["homeassistant"]["url"]:
            import ha
            obj = ha.HABackend(c["homeassistant"]["url"], c["homeassistant"]["token"])
        elif kind == "shelly":
            import shelly
            obj = shelly.ShellyBackend(lambda: hub_config.get("shelly"), lambda: hub_config.get("home_name"))
        elif kind == "demo":
            obj = devices.DemoBackend()
        else:
            obj = None
        if obj is not None:
            _wrap_for_consumers(obj)
            _wrap_pedestrian(obj)
        _backend.update(key=key, obj=obj)
    return _backend["obj"]


def _wrap_for_consumers(obj):
    """Jeder Schaltbefehl (App, Szene, Siri, Zentral aus) → Verbrauchs-Messung im Hintergrund."""
    orig = obj.command

    def command(did, cmd):
        res = orig(did, cmd)
        try:
            c = globals().get("consumers")
            if c is not None:
                d = devices.device_index(devices.apply_overrides(obj.structure())).get(did)
                if d:
                    c.observe(did, d, cmd)
        except Exception:
            pass
        return res
    obj.command = command

    orig_off = obj.central_off

    def central_off():
        c = globals().get("consumers")
        if c is not None:
            c.note_command()                # Zentral aus: viele Lichter gleichzeitig, nicht zuordnen
        return orig_off()
    obj.central_off = central_off


PED_ID = "ped:tor"


def _wrap_pedestrian(obj):
    """Fußgänger-Modus als eigenes „Gerät“ (Typ Tor) im Raum des Tors – damit er in Szenen, Räumen und Siri
    auswählbar ist. „Auslösen“ startet die gesperrte Abfolge (nur wenn vom Besitzer bestätigt)."""
    orig_struct, orig_cmd = obj.structure, obj.command

    def structure():
        s = orig_struct()
        ped = globals().get("pedestrian")
        if ped is None:                               # beim Hub-Start noch nicht geladen
            return s
        try:
            cfg = ped.load()
            open_id = cfg["devices"].get("open")
            target, name = None, "Tor"
            # nur wenn der Ablauf eingerichtet und bestätigt ist – und dann im Raum des gewählten „öffnen“-Ausgangs
            if cfg["confirmed"] and open_id:
                for fl in s.get("floors", []):
                    for r in fl.get("rooms", []):
                        for d in r.get("devices", []):
                            if d["id"] == open_id:
                                target, name = r, d["name"].replace(" öffnen", "").replace(" schließen", "")
            if target is not None and not any(d["id"] == PED_ID for d in target["devices"]):
                target["devices"].append({"id": PED_ID, "name": f"{name} – Fußgänger", "kind": "gate", "restricted": True})
        except Exception as e:
            print(f"[TOR] Fußgänger-Gerät: {e}", flush=True)
        sg = globals().get("smart_gates")
        if sg is not None:                            # Tor Süd/Nord zu (gate_smart) – im Raum des jeweiligen Tors
            try:
                sg.struct_fn = orig_struct
                rooms = [r for fl in s.get("floors", []) for r in fl.get("rooms", [])]
                for open_id, v in sg.virtual():
                    room = next((r for r in rooms if any(d["id"] == open_id for d in r.get("devices", []))), None)
                    if room is not None and not any(d["id"] == v["id"] for d in room["devices"]):
                        room["devices"].append(v)
            except Exception as e:
                print(f"[TOR] Tor Süd/Nord-Geräte: {e}", flush=True)
        return s

    def command(did, cmd):
        if did.startswith("gate:"):                   # Tor Süd/Nord auf / Stopp / zu
            if not cmd.get("trigger") and not cmd.get("on"):
                return None
            try:
                return smart_gates.command(did, "Szene/Befehl")
            except RuntimeError as e:
                raise RuntimeError(str(e))
        if did != PED_ID:
            ped, sg = globals().get("pedestrian"), globals().get("smart_gates")
            if sg is not None and cmd.get("trigger"):
                sg.note_sent(did)                     # eigener Impuls – beim Taster-Mitlesen nicht doppelt zählen
            res = orig_cmd(did, cmd)
            if ped is not None and cmd.get("trigger"):
                try:                                  # Torstellung schätzen (gate_ped.GateModel)
                    if not (sg is not None and sg.observe(did)):
                        ped.observe_command(did)
                except Exception as e:
                    print(f"[TOR] Schätzung: {e}", flush=True)
            return res
        if not cmd.get("trigger") and not cmd.get("on"):
            return None                               # „aus“ (z. B. Szenen-Stopp) → nichts tun
        try:
            return pedestrian.start("Szene/Befehl")
        except (ValueError, RuntimeError) as e:
            raise RuntimeError(str(e))
    obj.structure, obj.command = structure, command

    orig_off = obj.central_off

    def central_off():
        res = orig_off()
        ped = globals().get("pedestrian")
        if ped is not None:
            # 26.11. Michael: Zentral aus schaltet die Tor-Impulsausgänge nur AUS – das bewegt kein Tor. Früher wurde hier
            # die Schätzung gelöscht; danach galt ein per Wandtaster geöffnetes Tor als „vermutlich zu“. Ginge ein
            # Tor-Ausgang doch an, liest SmartGates.watch() das als Taster mit.
            print("[TOR] Zentral aus – Torstellung bleibt (Tor-Ausgänge werden mitgelesen)", flush=True)
        return res
    obj.central_off = central_off


def need_home():
    h = home()
    if h is None:
        raise HTTPException(status_code=409, detail="Noch kein Haus eingerichtet – Einrichtungsseite des Hubs öffnen")
    return h


def structure():
    try:
        return devices.apply_overrides(need_home().structure())
    except FileNotFoundError:
        raise HTTPException(status_code=409, detail="Noch keine LUXOR-Projektdatei (.lxp) hochgeladen")
    except PermissionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"Geräte nicht erreichbar: {e}")


# ---------------------------------------------------------------- Zugang & Rollen
_fails = {}          # IP → [Zeitpunkte fehlgeschlagener Versuche]


def client_ip(request: Request):
    """Echte Absender-IP. Über Caddy/Tailscale kommen Anfragen von 127.0.0.1 – dann zählt der
    letzte X-Forwarded-For-Eintrag (den hat der Proxy selbst gesetzt, nicht der Absender)."""
    host = request.client.host if request.client else "?"
    fwd = request.headers.get("x-forwarded-for")
    if fwd and host in ("127.0.0.1", "::1"):
        return fwd.split(",")[-1].strip()
    return host


def _throttle(ip):
    now = time.time()
    recent = [t for t in _fails.get(ip, []) if now - t < 600]
    _fails[ip] = recent
    if len(recent) >= 20:
        raise HTTPException(status_code=429, detail="Zu viele Fehlversuche – bitte 10 Minuten warten")


def person(request: Request, authorization: str = Header(default="")):
    ip = client_ip(request)
    _throttle(ip)
    key = authorization[7:] if authorization.startswith("Bearer ") else ""
    p = people.authenticate(key)
    if not p:
        _fails.setdefault(ip, []).append(time.time())
        raise HTTPException(status_code=401, detail="unauthorized")
    return p


def can_edit(p=Depends(person)):
    if p["role"] not in ("owner", "full"):
        raise HTTPException(status_code=403, detail="Als Gast nicht erlaubt")
    return p


def owner(p=Depends(person)):
    if p["role"] != "owner":
        raise HTTPException(status_code=403, detail="Nur der Besitzer darf das")
    return p


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def local_url():
    return hub_config.get("local_url") or f"http://{lan_ip()}:{PORT}"


def home_info():
    return {"name": hub_config.get("home_name"), "local": local_url(), "remote": hub_config.public_url(),
            "backend": hub_config.get("backend"), "version": VERSION}


PERMS = {
    "owner": {"edit": True, "people": True, "restricted": True, "climate": True, "update": True},
    "full": {"edit": True, "people": False, "restricted": True, "climate": True, "update": True},
    "guest": {"edit": False, "people": False, "restricted": False, "climate": False, "update": False},
}


def perms(p):
    """Rechte der Person: Rolle + Einzelrechte „Tor bedienen“ (Tore/Türen) und „Heizung einstellen“ (Heizung/Klima)."""
    r = dict(PERMS[p["role"]])
    if p.get("gate"):
        r["restricted"] = True
    if p.get("climate"):
        r["climate"] = True
    return r


# ---------------------------------------------------------------- Allgemein
@app.get("/api/health")
def health():
    return {"ok": True, "hub": "liesenberg-home", "version": VERSION}


@app.get("/api/me")
def me(p=Depends(person)):
    return {"person": p, "permissions": perms(p), "home": home_info()}


class JoinRequest(BaseModel):
    code: str
    device: str | None = None


@app.post("/api/join")
def join(body: JoinRequest, request: Request):
    ip = client_ip(request)
    _throttle(ip)
    key, p = people.claim(body.code)
    if not key:
        _fails.setdefault(ip, []).append(time.time())
        raise HTTPException(status_code=404, detail="Einladung ungültig oder abgelaufen")
    return {"key": key, "person": p, "permissions": perms(p), "home": home_info()}


# ---------------------------------------------------------------- Haus & Geräte
def _visible(s, p):
    """Gäste sehen Tore/Türen gar nicht erst (Heizung: nur anschauen, nicht ändern)."""
    if perms(p)["restricted"]:
        return s
    for fl in s["floors"]:
        for r in fl["rooms"]:
            r["devices"] = [d for d in r["devices"] if not d.get("restricted")]
    return s


@app.get("/api/home")
def home_structure(p=Depends(person)):
    s = _visible(structure(), p)
    s["name"] = hub_config.get("home_name")
    return s


@app.get("/api/home/state")
def home_state(ids: str = Query(...), p=Depends(person)):
    wanted = [i for i in ids.split(",") if i][:300]
    try:
        return need_home().states(wanted)
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"Geräte nicht erreichbar: {e}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.post("/api/home/device/{did:path}")
async def home_command(did: str, request: Request, p=Depends(person)):
    cmd = await request.json()
    d = devices.device_index(structure()).get(did)
    if not d:
        raise HTTPException(status_code=404, detail="Gerät unbekannt")
    if d.get("restricted") and not perms(p)["restricted"]:
        raise HTTPException(status_code=403, detail="Als Gast nicht erlaubt")
    if d.get("restricted") and pedestrian.busy():
        raise HTTPException(status_code=409, detail="Fußgänger-Ablauf läuft gerade – bitte warten")
    if d["kind"] == "heating" and not perms(p)["climate"]:
        raise HTTPException(status_code=403, detail="Als Gast nicht erlaubt")
    extra = {}
    try:
        if d["kind"] == "blind" and cmd.get("step") in ("up", "down"):
            cmd = {"position": _blind_step(did, cmd["step"])}
            extra = cmd
        need_home().command(did, cmd)
        if d["kind"] == "blind":
            if cmd.get("position") is not None:
                _blind_last[did] = (float(cmd["position"]), time.time())
            else:
                _blind_last.pop(did, None)             # Auf/Ab/Stopp: Position wieder vom IP1 lesen
    except KeyError:
        raise HTTPException(status_code=404, detail="Gerät unbekannt")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    print(f"[HAUS] {p['name']}: {d['name']} {cmd}", flush=True)
    return {"ok": True, **extra}


# Jalousie-Pfeile: ein Tipp fährt nur ein Stück (wie ein kurzer Tastendruck), ganz auf/zu geht über die Position.
# Das IP1 meldet die Ist-Position erst nach der Fahrt – schnelle Folgetipps rechnen vom letzten Ziel weiter.
_blind_last = {}


def _blind_step(did, direction):
    step = float(hub_config.get("blind.step_percent", 5))
    last = _blind_last.get(did)
    if last and time.time() - last[1] < 15:
        pos = last[0]
    else:
        pos = (need_home().states([did]).get(did) or {}).get("position")
        if pos is None:
            raise ValueError("Position der Jalousie unbekannt")
    new = max(0.0, min(100.0, float(pos) + (step if direction == "down" else -step)))
    _blind_last[did] = (new, time.time())
    return round(new)


@app.post("/api/home/central-off")
def central_off(p=Depends(person)):
    try:
        need_home().central_off()
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"ok": True}


# ---------------------------------------------------------------- Personen & Einladungen
def invite_link(code):
    q = {"c": code, "n": hub_config.get("home_name"), "l": local_url()}
    if hub_config.public_url():
        q["r"] = hub_config.public_url()
    return "liesenberghome://join?" + urllib.parse.urlencode(q)


class InviteRequest(BaseModel):
    name: str
    role: str = "guest"


@app.get("/api/people")
def people_list(p=Depends(owner)):
    return {"people": people.list_people()}


@app.post("/api/people")
def people_invite(body: InviteRequest, p=Depends(owner)):
    try:
        code, pid = people.create_invite(body.name, body.role)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"id": pid, "link": invite_link(code), "expiresInHours": people.INVITE_TTL // 3600}


class RoleChange(BaseModel):
    role: str


@app.put("/api/people/{pid}")
def people_role(pid: str, body: RoleChange, p=Depends(owner)):
    try:
        people.set_role(pid, body.role)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


class GateChange(BaseModel):
    gate: bool


@app.put("/api/people/{pid}/gate")
def people_gate(pid: str, body: GateChange, p=Depends(owner)):
    try:
        people.set_gate(pid, body.gate)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    print(f"[PERSONEN] {p['name']}: Tor bedienen für {pid} {'an' if body.gate else 'aus'}", flush=True)
    return {"ok": True}


class ClimateChange(BaseModel):
    climate: bool


@app.put("/api/people/{pid}/climate")
def people_climate(pid: str, body: ClimateChange, p=Depends(owner)):
    try:
        people.set_climate(pid, body.climate)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    print(f"[PERSONEN] {p['name']}: Heizung einstellen für {pid} {'an' if body.climate else 'aus'}", flush=True)
    return {"ok": True}


@app.delete("/api/people/{pid}")
def people_remove(pid: str, p=Depends(owner)):
    if pid == p["id"]:
        raise HTTPException(status_code=400, detail="Du kannst dich nicht selbst entfernen")
    people.remove(pid)
    push.remove_person(pid)
    faces.remove(_faces._key(pid))            # angelerntes Gesicht gehört der Person → mit löschen
    return {"ok": True}


# ---------------------------------------------------------------- Energie (evcc)
@app.get("/api/energy")
def energy(p=Depends(person)):
    url = hub_config.get("evcc.url")
    if not url:
        raise HTTPException(status_code=409, detail="evcc ist nicht eingerichtet")
    try:
        r = requests.get(f"{url.rstrip('/')}/api/state", timeout=5)
        r.raise_for_status()
        state = r.json()
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"evcc nicht erreichbar: {e}")
    # Jede PV-Quelle bekommt ihr Gebäude ("house" | "other"), eingestellt auf der Einrichtungsseite – Standard Haus
    sites = hub_config.get("evcc.sites", {}) or {}
    body = state.get("result", state) if isinstance(state, dict) else state
    for src in (body.get("pv") or []) if isinstance(body, dict) else []:
        if isinstance(src, dict):
            src["site"] = "other" if sites.get(src.get("title") or "") == "other" else "house"
    return state


# ---------------------------------------------------------------- Hub-Version & Update (die App zeigt „Update verfügbar")
import updater as _updater  # noqa: E402

updater = None          # wird nach dem Anlegen von push gestartet (unten)


def _vtuple(v):
    try:
        return tuple(int(x) for x in (v or "0").split("."))
    except ValueError:
        return (0,)


@app.get("/api/hub/version")
def hub_version(p=Depends(person)):
    """Installierte Version und – falls ein neueres, SIGNIERTES Paket bereitliegt – dessen Version."""
    u = updater
    latest = u.available() if u else None
    return {"installed": VERSION, "latest": latest or VERSION, "updateAvailable": bool(latest),
            "mode": hub_config.get("update.mode") or "ask", "last": u.last_result() if u else None}


@app.post("/api/hub/check")
def hub_check(p=Depends(can_edit)):
    """Sofort bei GitHub nach einem neuen, signierten Paket schauen (installiert nichts)."""
    if updater is None:
        raise HTTPException(status_code=503, detail="Updater startet noch")
    updater.refresh()
    return hub_version(p)


@app.post("/api/hub/update")
def hub_update(p=Depends(can_edit)):   # Besitzer + Vollzugriff, Gäste nicht
    """Signiertes Paket installieren: Sicherung → Installation → Gesundheitscheck → sonst automatisch zurück."""
    if updater is None:
        raise HTTPException(status_code=503, detail="Updater startet noch")
    try:
        out = updater.install()
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    print(f"[UPDATE] {p['name']} hat das Update gestartet: {out[-80:]}", flush=True)
    return {"ok": True, "message": "Update läuft – der Hub startet gleich neu."}


# ---------------------------------------------------------------- Sicherung (nur Besitzer, z. B. automatisch durch die App)
@app.get("/api/backup")
def backup(p=Depends(owner)):
    """Komplette Sicherung als .tgz – enthält Zugangsdaten, darum nur für den Besitzer."""
    from fastapi.responses import Response
    rc, data, err = setup_web._hubctl_bytes("backup")
    if rc != 0 or len(data) < 100:
        raise HTTPException(status_code=502, detail=f"Sicherung fehlgeschlagen: {err[-200:] or rc}")
    name = "".join(ch for ch in (hub_config.get("home_name") or "hub") if ch.isalnum()) or "hub"
    fn = f"hub-sicherung-{name}-{time.strftime('%Y-%m-%d')}.tgz"
    print(f"[SICHERUNG] {p['name']} hat eine Sicherung geladen ({len(data) // 1024} KB)", flush=True)
    return Response(data, media_type="application/gzip",
                    headers={"Content-Disposition": f'attachment; filename="{fn}"', "Cache-Control": "no-store"})


# ---------------------------------------------------------------- Energie-Verlauf (der Hub zeichnet jede Minute auf)
import energy_log as _elog  # noqa: E402

energy_history = _elog.EnergyLog(lambda: hub_config.get("evcc.url"))


@app.get("/api/energy/history")
def energy_day(date: str = "", p=Depends(person)):
    """Ein Tag (JJJJ-MM-TT, leer = heute): Minutenwerte + Summen in kWh."""
    try:
        d = _elog.parse_day(date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Datum bitte als JJJJ-MM-TT")
    return energy_history.day(d)


def _prices():
    pr = hub_config.get("prices", {}) or {}
    return {k: (float(pr[k]) if isinstance(pr.get(k), (int, float)) else None) for k in ("import", "export", "base_month")}


@app.get("/api/prices")
def prices_get(p=Depends(can_edit)):   # Kosten/Preise: Besitzer + Vollzugriff, nicht für Gäste
    return _prices()


@app.put("/api/prices")
async def prices_put(request: Request, p=Depends(can_edit)):
    """Strompreise fürs ganze Haus (Besitzer + Vollzugriff). Leere Werte = nicht gesetzt."""
    body = await request.json()
    new = {}
    for k in ("import", "export", "base_month"):
        v = body.get(k)
        if v in (None, ""):
            new[k] = None
            continue
        try:
            v = float(str(v).replace(",", "."))
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Ungültiger Preis: {k}")
        if not 0 <= v <= (500 if k == "base_month" else 5):
            raise HTTPException(status_code=400, detail=f"Preis außerhalb des Bereichs: {k}")
        new[k] = v
    hub_config.update({"prices": new})
    return _prices()


@app.get("/api/energy/summary")
def energy_summary(period: str = "day", date: str = "", p=Depends(can_edit)):
    """Kostenübersicht Tag/Woche/Monat (kWh + Euro nach den eingetragenen Preisen)."""
    try:
        d = _elog.parse_day(date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Datum bitte als JJJJ-MM-TT")
    return energy_history.summary(period, d, _prices())


import planner as _planner  # noqa: E402
import report as _report  # noqa: E402


@app.get("/api/energy/report")
def energy_report(month: str = "", p=Depends(can_edit)):
    """Monatsbericht (JJJJ-MM, leer = aktueller Monat) mit Vormonat und Vorjahresmonat."""
    if month and not re.fullmatch(r"\d{4}-\d{2}", month):
        raise HTTPException(status_code=400, detail="Monat bitte als JJJJ-MM")
    return _report.month_report(energy_history, _prices(), month or None)


@app.get("/api/energy/year")
def energy_year(year: int = 0, p=Depends(can_edit)):
    """Jahresrückblick (Monate, Summen, Rekorde)."""
    return _report.year_report(energy_history, _prices(), year or None)


@app.get("/api/energy/plan")
def energy_plan(p=Depends(person)):
    """Energie-Planer: beste Startzeiten für Geräte und Auto (Sonne, Preis, Grundverbrauch)."""
    extra = [_planner.VACUUM] if globals().get("vacuum") is not None and vacuum.configured and vacuum.status else []
    r = _planner.plan(_evcc_state(), energy_history, _prices(), extra=extra)
    for rec in r.get("recommendations", []):
        if rec["id"] == "vacuum":
            # Vorschlag nur – nie automatisch starten. App bietet „Erinnern", „Jetzt starten" (mit Rückfrage)
            # und „Als Zeitplan übernehmen" (Option „nur wenn niemand zuhause").
            rec["note"] = "Verbrauch geschätzt ≈ 0,5 kWh (Laden, Mopp waschen, Heißluft-Trocknen)"
            rec["someoneHome"] = someone_home()
            rec["devices"] = [{"id": d, "name": st.get("name")} for d, st in vacuum.status.items()]
    return r


def _evcc_state():
    url = hub_config.get("evcc.url")
    if not url:
        raise HTTPException(status_code=409, detail="evcc ist nicht eingerichtet")
    try:
        r = requests.get(f"{url.rstrip('/')}/api/state", timeout=5)
        r.raise_for_status()
        return r.json()
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"evcc nicht erreichbar: {e}")


def _best_window(profile, deadline=None):
    recs = _planner.plan(_evcc_state(), energy_history, _prices(), only=profile, deadline=deadline)["recommendations"]
    if not recs:
        raise HTTPException(status_code=400, detail="Kein passendes Zeitfenster – „fertig bis“ liegt zu früh")
    return recs[0]


import smartstart as _smartstart  # noqa: E402


@app.get("/api/smartstart")
def smartstart_list(p=Depends(person)):
    """Wasch-/Spül-/Trockenmaschinen aus Home Connect mit geplantem Auto-Start."""
    return {"devices": smartstart.devices()}


class SmartStartRequest(BaseModel):
    deadline: float | None = None    # Unix-Zeit „fertig bis" (optional)


@app.post("/api/smartstart/{ha_id}")
def smartstart_schedule(ha_id: str, body: SmartStartRequest, p=Depends(person)):   # alle Personen (z. B. Haushaltshilfe)
    try:
        return smartstart.schedule(ha_id, body.deadline, by=p["name"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class SmartNeed(BaseModel):
    watts: int | None = None         # eigener Wert „so viel Sonne muss da sein“ (W); None = gelernt/Standard


@app.put("/api/smartstart/{ha_id}/need")
def smartstart_need(ha_id: str, body: SmartNeed, p=Depends(person)):
    try:
        dev = smartstart.set_need(ha_id, body.watts)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    print(f"[SMARTSTART] {p['name']}: Mindest-Sonne {ha_id} = {body.watts or 'automatisch'}", flush=True)
    return dev or {"ok": True}


@app.delete("/api/smartstart/{ha_id}")
def smartstart_cancel(ha_id: str, p=Depends(person)):
    smartstart.cancel(ha_id)
    return {"ok": True}


@app.get("/api/energy/days")
def energy_days(limit: int = 31, p=Depends(person)):
    """Tageswerte (kWh) der letzten Tage – neuester zuerst."""
    return {"days": energy_history.days(max(1, min(limit, 400)))}


# ---------------------------------------------------------------- Daikin (Onecta)
import daikin as _daikin  # noqa: E402


def _room_names():
    try:
        return [r["name"] for f in structure()["floors"] for r in f["rooms"]]
    except HTTPException:
        return []


daikin = _daikin.Daikin(room_names=_room_names)


@app.get("/api/daikin")
def daikin_units(p=Depends(person)):
    return {"configured": daikin.configured, "loggedIn": daikin.auth.ready,
            "updated": daikin.updated, "error": daikin.error, "units": daikin.units}


class ClimateCommand(BaseModel):
    on: bool | None = None
    mode: str | None = None
    target: float | None = None


@app.put("/api/daikin/{unit_id}")
def daikin_set(unit_id: str, cmd: ClimateCommand, p=Depends(person)):
    if not perms(p)["climate"]:
        raise HTTPException(status_code=403, detail="Als Gast nicht erlaubt")
    try:
        return daikin.set(unit_id, on=cmd.on, mode=cmd.mode, target=cmd.target)
    except KeyError:
        raise HTTPException(status_code=404, detail="Gerät unbekannt")
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.get("/daikin/callback")
def daikin_callback(code: str = "", state: str = ""):
    """Ziel der Daikin-Anmeldung (über die öffentliche Hub-Adresse)."""
    from fastapi.responses import HTMLResponse
    if not code or state not in _daikin.PENDING_STATES:
        raise HTTPException(status_code=400, detail="Anmeldung bitte über die Einrichtungsseite starten")
    _daikin.PENDING_STATES.pop(state, None)
    try:
        daikin.auth.exchange_code(code)
        daikin._wake.set()
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    return HTMLResponse("<meta name=viewport content='width=device-width'><body style='font-family:-apple-system;"
                        "background:#0a0b0d;color:#eee;padding:40px'><h2>Daikin verbunden ✓</h2>"
                        "<p>Du kannst dieses Fenster schließen.</p>")


# ---------------------------------------------------------------- Home Connect (Bosch/Siemens)
import homeconnect as _hc  # noqa: E402

homeconnect = _hc.HomeConnect()
smartstart = _smartstart.SmartStart(homeconnect, _best_window)


def _surplus_w():
    """Überschuss jetzt in W: Einspeisung + Akku-Laden (evcc)"""
    s = _evcc_state()
    s = s.get("result", s)
    grid = s.get("grid") if isinstance(s.get("grid"), dict) else {}
    bat = s.get("battery") if isinstance(s.get("battery"), dict) else {}
    g = grid.get("power", s.get("gridPower")) or 0
    b = bat.get("power", s.get("batteryPower")) or 0
    return max(-g, 0) + max(-b, 0)


smartstart.surplus_fn = _surplus_w   # Auto-Start über Home Connect


homeconnect.on_event = lambda ha, title, body: push.send("washer", f"{_smartstart.label(ha)}: {title}", body) \
    if globals().get("push") is not None and push.configured else None

import oven_timer as _oven_timer  # noqa: E402

oven_timer = _oven_timer.OvenTimer(
    homeconnect, lambda title, body: push.send("washer", title, body)
    if globals().get("push") is not None and push.configured else None)


@app.get("/api/hc/{ha_id}")
def hc_detail(ha_id: str, fresh: bool = False, p=Depends(person)):
    try:
        out = dict(homeconnect.detail(ha_id, fresh=fresh))
        out["timer"] = oven_timer.get(ha_id)      # geplanter Start (Backofen-Startzeit, seit 2.65)
        return out
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.get("/api/hc/{ha_id}/program/{key}")
def hc_program(ha_id: str, key: str, p=Depends(person)):
    try:
        return homeconnect.program_options(ha_id, key)
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


class HCAction(BaseModel):
    action: str                     # start | stop | option | power
    key: str | None = None          # Programm- bzw. Options-Schlüssel
    value: float | int | str | bool | None = None
    options: dict | None = None     # beim Start: {Optionsschlüssel: Wert}


@app.post("/api/hc/{ha_id}/action")
def hc_action(ha_id: str, body: HCAction, p=Depends(can_edit)):
    try:
        if body.action == "start":
            homeconnect.start(ha_id, body.key, body.options)
        elif body.action == "stop":
            homeconnect.stop(ha_id)
        elif body.action == "option":
            homeconnect.set_option(ha_id, body.key, body.value)
        elif body.action == "power":
            homeconnect.set_power(ha_id, str(body.value))
        else:
            raise HTTPException(status_code=400, detail="Unbekannte Aktion")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    print(f"[HAUSGERÄTE] {p['name']}: {body.action} {body.key or ''} {body.value or ''}", flush=True)
    return {"ok": True}


class HCTimer(BaseModel):
    key: str                        # Programm-Schlüssel
    options: dict | None = None     # {Optionsschlüssel: Wert}, z. B. Temperatur + Dauer
    startAt: float | None = None    # Startzeit (Unix-Sekunden) …
    readyAt: float | None = None    # … oder Fertig-Zeit (dann Dauer nötig)
    duration: int | None = None     # Sekunden; sonst aus options[BSH.Common.Option.Duration]
    programName: str | None = None


@app.get("/api/hc/{ha_id}/timer")
def hc_timer_get(ha_id: str, p=Depends(person)):
    return {"timer": oven_timer.get(ha_id)}


@app.post("/api/hc/{ha_id}/timer")
def hc_timer_set(ha_id: str, body: HCTimer, p=Depends(can_edit)):
    """Backofen zu einer Uhrzeit starten („Start um" oder „Fertig um" + Dauer) – der Hub startet selbst."""
    try:
        job = oven_timer.schedule(ha_id, body.key, body.options, start_at=body.startAt, ready_at=body.readyAt,
                                  duration=body.duration, program_name=body.programName, by=p["name"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "timer": job}


@app.delete("/api/hc/{ha_id}/timer")
def hc_timer_cancel(ha_id: str, p=Depends(can_edit)):
    job = oven_timer.cancel(ha_id)
    if job:
        print(f"[OFEN-TIMER] {p['name']}: Startzeit für {job.get('name')} gelöscht", flush=True)
    return {"ok": True}


# ---------------------------------------------------------------- Miele@home (offizielle 3rd-Party-API)
import miele as _miele  # noqa: E402

miele = _miele.Miele()          # Mitteilungen werden weiter unten angebunden (push entsteht später)
smartstart.miele = miele        # Miele-Spüler/-Waschmaschinen auch in „Energie sparen"
_miele.LOCAL_URL_FN = lambda: local_url()


@app.get("/miele/callback")
def miele_callback(code: str = "", state: str = ""):
    """Ziel der Miele-Anmeldung (Redirect-URI aus dem Miele-Entwicklerportal)."""
    from fastapi.responses import HTMLResponse
    if not code or state not in _miele.PENDING:
        raise HTTPException(status_code=400, detail="Anmeldung bitte über die Einrichtungsseite starten")
    _miele.PENDING.pop(state, None)
    try:
        miele.auth.exchange_code(code)
        miele._wake.set()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Miele: {e}")
    return HTMLResponse("<meta name=viewport content='width=device-width'><body style='font-family:-apple-system;"
                        "background:#0a0b0d;color:#eee;padding:40px'><h2>Miele verbunden ✓</h2>"
                        "<p>Du kannst dieses Fenster schließen.</p>")


class MieleAction(BaseModel):
    action: str        # start | stop | pause | start_time (Min.) | light | power_on | power_off | target_temp | program | super…
    value: dict | int | float | bool | str | None = None


@app.get("/api/miele/{serial}")
def miele_detail(serial: str, p=Depends(person)):
    try:
        return miele.detail(serial)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Miele: {e}")


@app.post("/api/miele/{serial}/action")
def miele_action(serial: str, body: MieleAction, p=Depends(can_edit)):
    try:
        miele.action(serial, body.action, body.value)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Miele: {e}")
    print(f"[MIELE] {p['name']}: {body.action} {serial}", flush=True)
    return {"ok": True}


@app.get("/api/appliances")
def appliances(p=Depends(person)):
    # Home Connect (Bosch/Siemens) + Miele in einer Liste – die App zeigt beide gleich an
    lg_ = globals().get("lg")
    errors = [e for e in (homeconnect.error, miele.error, lg_.error if lg_ else None) if e]
    return {"configured": homeconnect.configured or miele.configured or bool(lg_ and lg_.configured),
            "loggedIn": homeconnect.auth.ready or miele.auth.ready or bool(lg_ and lg_.configured),
            "updated": max(homeconnect.updated or 0, miele.updated or 0, (lg_.updated if lg_ else 0) or 0),
            "error": " · ".join(errors) or None,
            "appliances": (homeconnect.list() if homeconnect.auth.ready else []) + miele.list() + (lg_.list() if lg_ else [])}


# ---------------------------------------------------------------- Musik (HomePods / AirPlay)
try:
    import music as _music
    music = _music.Music()
    _music_error = None
except Exception as _e:   # pyatv fehlt o. Ä. – Rest des Hubs läuft trotzdem
    music = None
    _music_error = str(_e)


def _need_music():
    if music is None:
        raise HTTPException(status_code=503, detail=f"Musik nicht verfügbar: {_music_error}")
    return music


@app.get("/api/music")
def music_state(p=Depends(person)):
    m = _need_music()
    return {"speakers": m.list(), "schedules": m.schedules, "radio": list(_music.RADIO), "error": m.error}


@app.post("/api/music/rescan")
def music_rescan(p=Depends(person)):
    _need_music().rescan()
    return {"ok": True}


class MusicCommand(BaseModel):
    action: str                     # play | pause | toggle | next | previous | volume | radio
    value: str | float | None = None


@app.post("/api/music/speaker/{speaker_id}")
def music_command(speaker_id: str, cmd: MusicCommand, p=Depends(person)):
    try:
        _need_music().command(speaker_id, cmd.action, cmd.value)
    except KeyError:
        raise HTTPException(status_code=404, detail="Lautsprecher unbekannt")
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"ok": True}


class MusicSchedule(BaseModel):
    id: str | None = None
    name: str = ""
    time: str                       # "06:45"
    days: list[int] = [0, 1, 2, 3, 4, 5, 6]   # 0 = Montag
    devices: list[str]
    action: str = "radio"           # radio | play | pause
    station: str | None = None
    volume: float | None = None     # 0–100
    enabled: bool = True


@app.put("/api/music/schedules")
def music_schedule_save(s: MusicSchedule, p=Depends(can_edit)):
    return _need_music().upsert_schedule(s.model_dump())


@app.delete("/api/music/schedules/{sid}")
def music_schedule_delete(sid: str, p=Depends(can_edit)):
    _need_music().delete_schedule(sid)
    return {"ok": True}


# ---------------------------------------------------------------- Szenen
import scenes as _scenes  # noqa: E402

scenes = _scenes.Scenes(home)


@app.get("/api/scenes")
def scenes_list(p=Depends(person)):
    return {"scenes": scenes.list()}


@app.put("/api/scenes")
async def scenes_save(request: Request, p=Depends(can_edit)):
    body = await request.json()
    if not isinstance(body, dict) or not body.get("name"):
        raise HTTPException(status_code=400, detail="Szene braucht einen Namen")
    return scenes.upsert(body)


@app.delete("/api/scenes/{sid}")
def scenes_delete(sid: str, p=Depends(can_edit)):
    scenes.delete(sid)
    return {"ok": True}


@app.post("/api/scenes/{sid}/run")
def scenes_run(sid: str, phase: str = "start", p=Depends(person)):
    if phase not in ("start", "stop"):
        raise HTTPException(status_code=400, detail="phase = start oder stop")
    try:
        return scenes.run(sid, phase, allow_gates=perms(p)["restricted"])   # Gäste lösen keine Tore aus
    except KeyError:
        raise HTTPException(status_code=404, detail="Szene nicht gefunden")


# ---------------------------------------------------------------- Panik (LUXOR)
# Panik am Taster (KNX 5/1/248 → IP1-Datenpunkt 15 „Panik“) schaltet alle Panik-Ausgänge fest ein – normale Aus-Befehle
# wirken dann nicht, und „Pedestrien“ geht mit an (23.10.: dadurch Fußgänger-Ablauf → Tor auf). Der Hub liest den
# Datenpunkt alle paar Sekunden, zeigt ihn in der App, beendet Panik auf Wunsch (Datenpunkt „aus“, wie die LUXOR-App)
# und startet währenddessen keinen Fußgänger-Ablauf.
PANIC_DP = 15
_panic = {"active": False, "since": None, "known": False, "dp": None}


def _panic_dp():
    """Datenpunkt-Nummer – nur, wenn das IP1 ihn wirklich „Panik“ nennt (andere Anlagen: kein Panik-Modus)."""
    if hub_config.get("backend") != "luxor":
        return None
    want = int(hub_config.get("luxor.panic_dp", PANIC_DP))
    if _panic.get("checked") != (luxor.host, want):
        try:
            code, text = luxor.raw_get(f"/rest/datapoints/{want}")
            name = json.loads(text).get("description", {}).get("name", "") if code == 200 else ""
        except Exception:
            return None                      # IP1 nicht erreichbar → später nochmal prüfen
        _panic["checked"] = (luxor.host, want)
        _panic["dp"] = want if ("panik" in name.lower() or "panic" in name.lower()) else None
        print(f"[PANIK] Datenpunkt {want} „{name}“ → " + ("wird überwacht" if _panic["dp"] else "kein Panik-Modus"), flush=True)
    return _panic["dp"]


def _panic_set(on, who=None):
    _panic["known"] = True
    if on == _panic["active"]:
        return
    _panic.update(active=on, since=time.time() if on else None)
    if on:
        print("[PANIK] aktiv – Panik-Ausgänge fest an, Fußgänger-Ablauf gesperrt", flush=True)
        if globals().get("push"):                  # Mitteilung an alle iPhones (push wird weiter unten angelegt)
            push.send("panic", "Panik-Modus aktiv", "Lichter und Markisen bleiben an, Aus-Befehle wirken nicht. Beenden in der App.")
    else:
        print("[PANIK] beendet" + (f" von {who}" if who else " (am IP1/in der LUXOR-App)"), flush=True)


def panic_read():
    """Panik jetzt am IP1 lesen → True/False, None = unbekannt (kein LUXOR, nicht erreichbar)."""
    dp = _panic_dp()
    if dp is None:
        return None
    try:
        v = luxor.get(dp)
    except Exception:
        v = None
    if v is None:
        return None
    _panic_set(bool(v))
    return bool(v)


def _panic_block():
    return "Panik-Modus aktiv – Fußgänger-Ablauf gesperrt" if panic_read() else None


def _panic_loop():
    time.sleep(5)                                  # erst, wenn der Hub fertig gestartet ist
    while True:
        try:
            panic_read()
        except Exception as e:
            print(f"[PANIK] Lesen fehlgeschlagen: {e}", flush=True)
        time.sleep(3)


threading.Thread(target=_panic_loop, daemon=True).start()


def _panic_info(p):
    return {"active": _panic["active"], "since": _panic["since"], "known": _panic["known"],
            "available": _panic["dp"] is not None, "canEnd": p["role"] in ("owner", "full")}


@app.get("/api/panic")
def panic_get(p=Depends(person)):
    return _panic_info(p)


@app.post("/api/panic/end")
def panic_end(p=Depends(can_edit)):
    dp = _panic_dp()
    if dp is None:
        raise HTTPException(status_code=404, detail="Kein Panik-Modus (nur bei LUXORliving)")
    print(f"[PANIK] {p['name']}: Panik beenden", flush=True)
    if not luxor.set(dp, False):
        raise HTTPException(status_code=502, detail="IP1 hat das Beenden nicht angenommen")
    time.sleep(0.5)
    if luxor.get(dp) is False:
        _panic_set(False, p["name"])
    else:
        print("[PANIK] nach dem Beenden noch aktiv?", flush=True)
    return _panic_info(p)


# ---------------------------------------------------------------- Tor: Fußgänger-Modus
import gate_ped as _gate_ped  # noqa: E402

pedestrian = _gate_ped.Pedestrian(lambda did, cmd: need_home().command(did, cmd),
                                  lambda title, body: push.send("weekly", title, body),
                                  blocked_fn=_panic_block)


def _gate_devices():
    try:
        return [{"id": d_id, "name": d["name"]} for d_id, d in devices.device_index(structure()).items() if d["kind"] == "gate" and not d_id.startswith("gate:")]
    except Exception:
        return []


def _need_gate(p):
    if not perms(p)["restricted"]:
        raise HTTPException(status_code=403, detail="Kein Tor-Recht")
    return p


def _read_on(did):
    """Ein/Aus-Zustand eines LUXOR-Ausgangs direkt lesen (auch bei Impuls-Geräten, über „StatusOnOff“)."""
    h = home()
    if h is None or not hasattr(h, "_functions"):
        return None
    f = h._functions().get(did)
    dp = f and (f["datapoints"].get("StatusOnOff") or f["datapoints"].get("OnOff"))
    rest = devices.lxp_rest(dp) if dp else None
    v = h.luxor.get(rest) if rest else None
    return None if v is None else bool(v)


pedestrian.watch(_read_on)

import gate_smart as _gate_smart  # noqa: E402

smart_gates = _gate_smart.SmartGates(
    lambda did, cmd: need_home().command(did, cmd),
    busy_fn=lambda g: pedestrian.busy() and pedestrian.load()["devices"].get("open") == g["open"])
smart_gates.watch(_read_on)                         # Wandtaster am Tor → Torstellung nachführen


def _smart_ped(key, g):
    """Tor-Karte „Fußgänger“: Tor mit dem eingerichteten Fußgänger-Ablauf (Süd) → bestehender Ablauf, sonst None."""
    if pedestrian.load()["devices"].get("open") == g["open"]:
        return pedestrian.start
    return None


def _smart_ped_cfg():
    cfg = pedestrian.load()
    return {"gap": _gate_ped.gap_seconds(cfg["steps"]) or 3.5, "stale": cfg["stale"]}


smart_gates.ped_fn = _smart_ped
smart_gates.ped_cfg_fn = _smart_ped_cfg
smart_gates.blocked_fn = _panic_block


def _seed_gate_scenes():
    """Szenen „Tor Süd/Nord auf, Stopp, zu“ einmal anlegen, sobald LUXOR geladen ist."""
    for _ in range(20):
        try:
            if home() is not None:
                structure()                           # setzt smart_gates.struct_fn und belegt die Tore
                if smart_gates.gates():
                    smart_gates.seed_scenes(scenes)
                    return
        except Exception as e:
            print(f"[TOR] Tor-Szenen: {e}", flush=True)
        time.sleep(30)


threading.Thread(target=_seed_gate_scenes, daemon=True).start()


# ---------------------------------------------------------------- Windalarm → Tor zu (wind_gate.py)
import wind_gate as _wind_gate  # noqa: E402


def _wind_read(dp):
    if hub_config.get("backend") != "luxor":
        return None
    return luxor.get(dp)


try:                                          # 2.66.8 (Michael 10.12.): Standard 50 km/h, gespeicherte 40 → 50
    _wind_mig = _wind_gate.migrate_kmh(hub_config.get("wind_gate") or {})
    if _wind_mig:
        hub_config.update({"wind_gate": _wind_mig})
        if "kmh" in _wind_mig:
            print(f"[WIND] Schwelle {_wind_gate.OLD_KMH} → {_wind_mig['kmh']} km/h (neuer Standard)", flush=True)
except Exception as _e:
    print(f"[WIND] Migration: {_e}", flush=True)
wind_gate = _wind_gate.WindGate(
    smart_gates, _wind_read,
    lambda title, body: push.send("wx_gust", title, body, aps_extra={"interruption-level": "time-sensitive"}),
    lambda: hub_config.get("wind_gate") or {})
wind_gate.loop()


# ---------------------------------------------------------------- Tor-Pico: echte Rückmeldung (gate_pico.py, nur lesen)
import gate_pico as _gate_pico  # noqa: E402


def _pico_gate(key):
    g = smart_gates.gates().get(key)
    return (smart_gates.model(g), g["name"]) if g else (None, None)


def _pico_cfg(key):
    """Einstellung des Tor-Picos für Tor key: „gate_picos“[key] (ab 2.66.0), sonst das alte „gate_pico“, wenn es zu
    diesem Tor gehört."""
    per = (hub_config.get("gate_picos") or {}).get(key)
    if per is not None:
        return {**per, "gate": key}
    leg = hub_config.get("gate_pico") or {}
    if (leg.get("gate") or "sued") == key:
        return {**leg, "gate": key}
    return {}


def _gate_people():
    """Personen mit Tor-Recht (Besitzer, Vollzugriff, „Tor bedienen“) – bekommen die Tor-Pico-Ausfallmeldung."""
    try:
        return [q["id"] for q in people.list_people() if perms(q)["restricted"]]
    except Exception as e:
        print(f"[TOR-PICO] Personen: {e}", flush=True)
        return None


def _gate_alert(title, body):
    # Michael 5.12.: fällt Tor Süd aus (Lichtschranke für beide Tore), muss die App auf jeden Fall Bescheid geben.
    push.send("gate", title, body, person_ids=_gate_people(), aps_extra={"interruption-level": "time-sensitive"})


def _gate_name(key):
    g = smart_gates.gates().get(key)
    return g["name"] if g else None


gate_picos = {k: _gate_pico.GatePico(
    (lambda k=k: _pico_cfg(k)), _pico_gate,
    lambda title, body: push.send("weekly", title, body, aps_extra={"interruption-level": "time-sensitive"}),
    alert_fn=_gate_alert, key=k, name_fn=_gate_name, state_dir=hub_config.DATA_DIR) for k in ("sued", "nord")}
gate_pico = gate_picos[(hub_config.get("gate_pico") or {}).get("gate") or "sued"]   # alte Schnittstelle (eine Seite)


def _pico_running(key):
    """Tor-Pico frisch lesen: Motor läuft? → True/False, None = kein Pico / nicht erreichbar (für „Tor … Stopp“)."""
    gp = gate_picos.get(key)
    if gp is None or not gp.active():
        return None
    try:
        st = gp.fetch(gp.cfg()["url"], 2.0)
    except Exception:
        return None
    r = st.get("motor_running") if isinstance(st, dict) else None
    return r if isinstance(r, bool) else None


smart_gates.running_fn = _pico_running
# 2.66.8 (Michael 10.12.): Windschutz prüft seine Fahrt über den Tor-Pico und meldet die Endstellung (Thema Tor)
wind_gate.pico_fn = lambda k: gate_picos.get(k)
wind_gate.gate_push_fn = lambda title, body: push.send("gate", title, body, person_ids=_gate_people(),
                                                       aps_extra={"interruption-level": "time-sensitive"})
for _gp in gate_picos.values():
    _gp.loop()


def _pico_autopeer():
    """Nord noch nicht eingestellt? Süd meldet in /status die Partner-Adresse (Firmware 2.4.0) → übernehmen."""
    while True:
        try:
            if not gate_picos["nord"].cfg().get("url"):
                for k, gp in gate_picos.items():
                    det = ((gp.status or {}).get("photocell_detail") or {})
                    ip = (det.get("peer") or {}).get("ip")
                    if gp.online() and det.get("role") == "source" and ip:
                        other = "nord" if k == "sued" else "sued"
                        if not gate_picos[other].cfg().get("url"):
                            hub_config.update({"gate_picos": {other: {"enabled": True, "url": f"http://{ip}"}}})
                            print(f"[TOR-PICO] Partner-Pico für {other} übernommen: {ip}", flush=True)
        except Exception as e:
            print(f"[TOR-PICO] Partner: {e}", flush=True)
        time.sleep(60)


threading.Thread(target=_pico_autopeer, daemon=True, name="gate-pico-peer").start()


def _pedestrian_pico():
    """Fährt ein Tor-Pico den Fußgänger-Ablauf selbst (Firmware ≥ 2.5.0, Einstellung „pedestrian_pico“)? Nur für das Tor,
    dessen „öffnen“-Ausgang der Fußgänger-Ablauf benutzt (Tor Süd). Sonst None → Hub taktet wie bisher über KNX."""
    open_id = pedestrian.load()["devices"].get("open")
    for k, gp in gate_picos.items():
        g = smart_gates.gates().get(k)
        if g and g.get("open") == open_id and gp.pedestrian_ready():
            return gp
    return None


pedestrian.pico_fn = _pedestrian_pico


def _gate_pico_info(gp=None):
    gp = gp or gate_pico
    key = gp.gate_key()
    g = smart_gates.gates().get(key) if gp.active() else None
    est, devs = None, []
    if g:
        e = smart_gates.model(g).estimate()
        est = {**e, "text": _gate_ped._fmt(e)}
        devs = [g["open"], g["step"]] + [f"{_gate_smart.PREFIX}{key}:{a}" for a, _ in _gate_smart.SmartGates.ACTS]
        if pedestrian.load()["devices"].get("open") == g["open"]:
            devs.append(PED_ID)
    out = gp.info(est, g["name"] if g else None, devs)
    if g:
        out["smart"] = True                           # 2.66.4: Tor-Karte Auf/Stopp/Zu über /api/gate/smart (KNX + Pico-Stellung)
        # 2.66.6: Fußgänger-Button je Tor (Süd: eingerichteter Ablauf muss bestätigt sein; Nord: Hub-Plan über KNX)
        pcfg = pedestrian.load()
        out["pedestrian"] = bool(pcfg["confirmed"]) if pcfg["devices"].get("open") == g["open"] else True
    return out


@app.get("/api/gate/pico")
def gate_pico_get(p=Depends(person)):
    """Tor-Pico: echte Torstellung (Endlagen, Motor, Lichtschranke) – {"enabled": false} ohne Tor-Pico."""
    _need_gate(p)
    return _gate_pico_info()


@app.get("/api/gate/picos")
def gate_picos_get(p=Depends(person)):
    """Beide Tor-Picos (ab 2.66.0): Liste der eingerichteten, Süd zuerst. Startseite: Auf / Zu / Stopp."""
    _need_gate(p)
    return {"picos": [_gate_pico_info(gp) for gp in gate_picos.values() if gp.active()]}


@app.post("/api/gate/pico/{gate}/{cmd}")
def gate_pico_command(gate: str, cmd: str, p=Depends(person)):
    """Befehl an den Tor-Pico: auf | zu | stopp | start (Start = Handsender-Impuls 单键). Stopp nur, wenn der Motor läuft (sonst passiert nichts)."""
    _need_gate(p)
    gp = gate_picos.get(gate)
    if gp is None:
        raise HTTPException(status_code=404, detail="Unbekanntes Tor")
    try:
        r = gp.command(cmd, p["name"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {**r, "pico": _gate_pico_info(gp)}


@app.post("/api/gate/smart/{gate}/{act}")
def gate_smart_command(gate: str, act: str, p=Depends(person)):
    """Tor-Karte (Michael 9.12.): auf | stopp | zu | fuss (10.12.). Auf/Zu über KNX mit der Stellung vom Tor-Pico, Stopp
    nur wenn der Tor-Pico „Motor läuft“ meldet, Fußgänger: Süd bestehender Ablauf, Nord Hub-Plan. → {ok, why, text, pico}"""
    _need_gate(p)
    if gate not in smart_gates.gates() or act not in ("auf", "stopp", "zu", "fuss"):
        raise HTTPException(status_code=404, detail="Unbekanntes Tor oder Befehl")
    try:
        r = smart_gates.command(f"{_gate_smart.PREFIX}{gate}:{act}", p["name"])
    except KeyError:
        raise HTTPException(status_code=404, detail="Unbekanntes Tor")
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    name = smart_gates.gates()[gate]["name"]
    word = {"auf": "Auf", "stopp": "Stopp", "zu": "Zu", "fuss": "Fußgänger"}[act]
    why = r.get("why") or ""
    sent = why not in ("fährt schon auf", "ist schon offen", "steht schon", "fährt schon zu", "ist schon zu")
    gp = gate_picos.get(gate)
    return {**r, "sent": sent, "text": f"{name}: {word} – {why}" if why else f"{name}: {word} gesendet",
            "pico": _gate_pico_info(gp) if gp is not None and gp.active() else None}


@app.get("/api/wind-gate")
def wind_gate_info(p=Depends(person)):
    """Windalarm-Tor-Automatik: Alarm, Einstellung, letzter Ablauf."""
    return wind_gate.info()


@app.post("/api/wind-gate/test")
def wind_gate_test(p=Depends(owner)):
    """Wie bei Windalarm: Mitteilung + Tor schließen (zum Ausprobieren, nur Besitzer)."""
    print(f"[WIND] {p['name']}: Test", flush=True)
    return {"ok": True, "result": wind_gate.trigger(f"Test ({p['name']})")}


@app.get("/api/gate/pedestrian")
def gate_ped_get(p=Depends(person)):
    _need_gate(p)
    cfg = pedestrian.load()
    gates = _gate_devices()
    if not cfg.get("trigger"):                   # Vorschlag: LUXOR-Ausgang „Pedestrien“ als Auslöser (Taster Garage)
        for d_id, d in devices.device_index(structure()).items():
            if "pedestri" in d["name"].lower() and d_id != PED_ID:
                cfg["trigger"] = d_id
    if not cfg["devices"]:                       # Vorschlag aus den Namen (Michael: „öffnen“ + Start/Stop/Auf-Taster)
        for g in gates:
            n = g["name"].lower()
            if ("außen" in n or "süd" in n) and "öffnen" in n:
                cfg["devices"]["open"] = g["id"]
            elif ("außen" in n or "süd" in n) and "schließen" in n:
                cfg["devices"]["step"] = g["id"]
    return {**cfg, "gates": gates, "problem": pedestrian.problem(cfg), "state": pedestrian.state,
            "position": pedestrian.model.estimate()}


@app.put("/api/gate/pedestrian")
async def gate_ped_put(request: Request, p=Depends(person)):       # jeder, der das Tor bedienen darf
    _need_gate(p)
    cfg = pedestrian.save(await request.json())
    print(f"[TOR] {p['name']}: Fußgänger-Ablauf gespeichert {cfg}", flush=True)
    return {**cfg, "problem": pedestrian.problem(cfg)}


@app.get("/api/gate/pedestrian/state")
def gate_ped_state(p=Depends(person)):
    """Nur der Laufzustand (für die Animation in der App, wird während des Ablaufs oft abgefragt)."""
    _need_gate(p)
    out = {**pedestrian.state, "now": time.time(), "position": pedestrian.model.estimate()}
    open_id = pedestrian.load()["devices"].get("open")
    gp = next((x for k, x in gate_picos.items() if x.active() and (smart_gates.gates().get(k) or {}).get("open") == open_id),
              gate_pico if gate_pico.active() else None)
    if gp is not None:
        out["pico"] = _gate_pico_info(gp)
    return out


@app.post("/api/gate/pedestrian/run")
def gate_ped_run(p=Depends(person)):
    _need_gate(p)
    try:
        r = pedestrian.start(p["name"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    print(f"[TOR] {p['name']}: Fußgänger-Ablauf gestartet ({r['seconds']:.1f} s)", flush=True)
    return r


@app.post("/api/gate/pedestrian/cancel")
def gate_ped_cancel(p=Depends(person)):
    _need_gate(p)
    pedestrian.cancel()
    return {"ok": True}


# ---------------------------------------------------------------- Ankommen: Straßen rund ums Haus (fürs Tor)
# „Tor auf, wenn man über die Straße kommt“: einmal die befahrbaren Straßen im Umkreis aus OpenStreetMap laden
# (ohne Feld-/Waldwege, Fuß-, Rad- und Reitwege) und zwischenspeichern. Die App prüft beim Heimkommen, ob die
# letzten Standorte auf einer dieser Straßen lagen. Gesendet wird nur der Umkreis-Mittelpunkt an Overpass (OSM).
_ROADS_FILE = os.path.join(hub_config.DATA_DIR, "arrival-roads.json")
_ROADS_TYPES = ("motorway|trunk|primary|secondary|tertiary|motorway_link|trunk_link|primary_link|secondary_link|"
                "tertiary_link|unclassified|residential|living_street|service|road")
_OVERPASS = ("https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter",
             "https://maps.mail.ru/osm/tools/overpass/api/interpreter")
_roads_lock = threading.Lock()


def _roads_fetch(lat, lon, radius=1500):
    q = (f'[out:json][timeout:60];way(around:{radius},{lat:.5f},{lon:.5f})[highway~"^({_ROADS_TYPES})$"]'
         f'[area!=yes];out tags geom;')
    last = "keine Antwort"
    for url in _OVERPASS:
        try:
            r = requests.post(url, data={"data": q}, timeout=90,
                              headers={"User-Agent": f"LiesenbergHome-hub/{VERSION}"})
            if r.status_code != 200 or not r.text.lstrip().startswith("{"):
                last = f"{url.split('/')[2]}: HTTP {r.status_code}"
                continue
            roads = []
            for e in r.json().get("elements", []):
                g = e.get("geometry") or []
                if len(g) >= 2:
                    roads.append([[round(p["lat"], 6), round(p["lon"], 6)] for p in g])
            return roads, None
        except Exception as e:
            last = f"{url.split('/')[2]}: {e}"
    return None, last


def _roads_load():
    try:
        with open(_ROADS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _roads_job(lat, lon, key):
    """Im Hintergrund laden (Overpass braucht manchmal über eine Minute)."""
    try:
        roads, err = None, None
        for attempt in range(3):                      # OSM-Server sind oft ausgelastet → bis zu 3 Runden
            roads, err = _roads_fetch(lat, lon)
            if roads is not None:
                break
            print(f"[ANWESENHEIT] Straßen laden fehlgeschlagen (Versuch {attempt + 1}/3): {err}", flush=True)
            time.sleep(60 * (attempt + 1))
        if roads is None:
            return
        data = {"key": key, "lat": lat, "lon": lon, "at": int(time.time()), "source": "OpenStreetMap", "roads": roads}
        with open(_ROADS_FILE + ".tmp", "w") as f:
            json.dump(data, f)
        os.replace(_ROADS_FILE + ".tmp", _ROADS_FILE)
        print(f"[ANWESENHEIT] {len(roads)} Straßen rund ums Haus geladen (OpenStreetMap)", flush=True)
    finally:
        _roads_lock.release()


@app.get("/api/arrival/roads")
def arrival_roads(lat: float, lon: float, refresh: bool = False, p=Depends(person)):
    key = f"{lat:.4f},{lon:.4f}"
    cache = _roads_load()
    # gleiches Haus, auch wenn jedes iPhone sein „Zuhause“ ein paar Meter anders gespeichert hat (< 300 m)
    same = cache.get("key") == key or (cache.get("lat") is not None and
                                       math.hypot((cache["lat"] - lat) * 111320,
                                                  (cache["lon"] - lon) * 111320 * math.cos(math.radians(lat))) < 300)
    fresh = same and time.time() - cache.get("at", 0) < 60 * 86400
    if fresh and not refresh:
        return cache
    loading = not _roads_lock.acquire(blocking=False)
    if not loading:
        threading.Thread(target=_roads_job, args=(lat, lon, key), daemon=True).start()
    # alte Daten (gleiches Haus) weiter nutzen, bis die neuen da sind
    roads = cache.get("roads", []) if same else []
    return {"key": key, "roads": roads, "at": cache.get("at"), "pending": True}


# ---------------------------------------------------------------- Ankommen (fürs ganze Haus) / Wegfahren (je Person)
# Geräte + Zustand („beim Heimkommen: Flur an, Außenlicht 60 %“), optional nur bei Dunkelheit.
# „Beim Ankommen“ gilt seit 2.63.0 für ALLE Handys gleich (Schlüssel "_house", nur Besitzer/Vollzugriff ändern es),
# „Beim Wegfahren“ bleibt je Person. Gespeichert und ausgeführt hier – das iPhone schickt nur einen kurzen Befehl.
# Tore/Türen sind NIE Teil der Liste (das Tor öffnet die App mit ihren eigenen Regeln).
_ARRIVAL_ACTIONS_FILE = os.path.join(hub_config.DATA_DIR, "arrival-actions.json")
_arrival_lock = threading.Lock()


def _arrival_actions_all():
    try:
        with open(_ARRIVAL_ACTIONS_FILE) as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _clean_list(v):
    v = v if isinstance(v, dict) else {}
    out = []
    for a in (v.get("actions") or [])[:80]:
        if not isinstance(a, dict) or not a.get("fid"):
            continue
        b = {k: a[k] for k in ("fid", "name", "on", "level", "position", "target") if a.get(k) is not None}
        if a.get("when") in ("always", "dark"):
            b["when"] = a["when"]
        out.append(b)
    return {"onlyDark": bool(v.get("onlyDark", False)), "actions": out}


def _is_dark(now=None):
    now = now or datetime.now()
    rise = _scenes._sun_time(now.date(), rising=True)
    sset = _scenes._sun_time(now.date(), rising=False)
    if rise is None or sset is None:
        return now.hour >= 19 or now.hour < 7
    return now < rise or now > sset


_HOUSE_KEY = "_house"


def _write_arrival(allp):
    with open(_ARRIVAL_ACTIONS_FILE + ".tmp", "w") as f:
        json.dump(allp, f)
    os.replace(_ARRIVAL_ACTIONS_FILE + ".tmp", _ARRIVAL_ACTIONS_FILE)


def _house_arrive():
    """Globale Ankommen-Liste. Fehlt sie noch (Hub vor 2.63.0), einmalig aus der Liste einer Person übernehmen:
    bevorzugt ein Besitzer, sonst die Person mit den meisten Geräten – und gleich speichern."""
    with _arrival_lock:
        allp = _arrival_actions_all()
        if isinstance(allp.get(_HOUSE_KEY), dict):
            return _clean_list(allp[_HOUSE_KEY].get("arrive"))
        roles = {q["id"]: q.get("role") for q in people.list_people()}
        cands = []
        for pid, v in allp.items():
            if pid == _HOUSE_KEY or not isinstance(v, dict):
                continue
            lst = _clean_list(v.get("arrive"))
            if lst["actions"]:
                cands.append((roles.get(pid) == "owner", len(lst["actions"]), pid, lst))
        seed = max(cands, key=lambda c: c[:2])[3] if cands else _clean_list(None)
        allp[_HOUSE_KEY] = {"arrive": seed}
        try:
            _write_arrival(allp)
            if cands:
                print(f"[ANKOMMEN] Liste fürs ganze Haus übernommen ({len(seed['actions'])} Geräte)", flush=True)
        except OSError as e:
            print(f"[ANKOMMEN] Speichern der Hausliste fehlgeschlagen: {e}", flush=True)
        return seed


def _arrival_payload(p, leave):
    return {"arrive": _house_arrive(), "leave": leave, "dark": _is_dark(),
            "arriveGlobal": True, "canEditArrive": bool(perms(p)["edit"])}


@app.get("/api/arrival/actions")
def arrival_actions_get(p=Depends(person)):
    mine = _arrival_actions_all().get(p["id"], {})
    return _arrival_payload(p, _clean_list(mine.get("leave") if isinstance(mine, dict) else None))


@app.put("/api/arrival/actions")
async def arrival_actions_put(request: Request, p=Depends(person)):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Ungültig")
    _house_arrive()                                   # Hausliste ggf. erst anlegen (Migration), bevor wir schreiben
    with _arrival_lock:
        allp = _arrival_actions_all()
        mine = allp.get(p["id"]) if isinstance(allp.get(p["id"]), dict) else {}
        mine["leave"] = _clean_list(body.get("leave"))
        mine.pop("arrive", None)                      # Ankommen steht nur noch in "_house"
        allp[p["id"]] = mine
        # Alte Apps schicken "arrive" immer mit – nur Besitzer/Vollzugriff dürfen die Hausliste ändern, sonst ignorieren
        if "arrive" in body and perms(p)["edit"]:
            allp[_HOUSE_KEY] = {"arrive": _clean_list(body.get("arrive"))}
        _write_arrival(allp)
    return _arrival_payload(p, mine["leave"])


@app.post("/api/arrival/run")
def arrival_actions_run(phase: str = "arrive", p=Depends(person)):
    if phase not in ("arrive", "leave"):
        raise HTTPException(status_code=400, detail="phase = arrive oder leave")
    if phase == "arrive":
        lst = _house_arrive()
    else:
        mine = _arrival_actions_all().get(p["id"], {})
        lst = _clean_list(mine.get("leave") if isinstance(mine, dict) else None)
    dark = _is_dark()
    h = home()
    if h is None:
        raise HTTPException(status_code=503, detail="Kein Haus eingerichtet")
    idx = devices.device_index(h.structure())
    done, skipped, errors = [], 0, []
    for a in lst["actions"]:
        when = a.get("when") or ("dark" if lst["onlyDark"] else "always")
        if when == "dark" and not dark:
            skipped += 1
            continue
        did = _scenes.Scenes._did(a)
        d = idx.get(did)
        if not d or d["kind"] == "gate":
            continue
        cmd = _scenes.Scenes._cmd(d["kind"], a, "start")
        if not cmd:
            continue
        try:
            h.command(did, cmd)
            done.append(d["name"])
        except Exception as e:
            errors.append(f"{d['name']}: {e}")
    print(f"[{'ANKOMMEN' if phase == 'arrive' else 'WEGFAHREN'}] {p['name']}: {len(done)} Geräte"
          + (f", {skipped} nur bei Dunkelheit übersprungen" if skipped else "") + (f", Fehler {errors[:3]}" if errors else ""), flush=True)
    return {"ok": not errors, "done": done, "skipped": skipped, "dark": dark, "errors": errors[:5]}


# ---------------------------------------------------------------- Ältere App-Versionen (LUXOR direkt)
@app.get("/api/luxor/project")
def luxor_project(p=Depends(can_edit)):
    h = need_home()
    if not isinstance(h, devices.LuxorBackend):
        raise HTTPException(status_code=409, detail="Nur mit LUXORliving")
    try:
        data = h.project()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Keine .lxp-Datei")
    import copy
    data = copy.deepcopy(data)
    names = devices.room_names()
    for fl in data["floors"]:
        for r in fl["rooms"]:
            r["name"] = names.get(r["name"], r["name"])
    return data


@app.get("/api/luxor/values")
def luxor_values(ids: str = Query(...), p=Depends(can_edit)):
    try:
        dps = sorted({int(x) for x in ids.split(",") if x.strip()})[:200]
    except ValueError:
        raise HTTPException(status_code=400, detail="ids müssen Zahlen sein")
    results = [luxor.get(devices.lxp_rest(dp)) if devices.lxp_rest(dp) else None for dp in dps]
    return {str(dp): v for dp, v in zip(dps, results) if v is not None}


class WriteValue(BaseModel):
    id: int
    value: bool | int | float


@app.put("/api/luxor/value")
def luxor_write(body: WriteValue, p=Depends(can_edit)):
    dp = devices.lxp_rest(body.id)
    if dp is None:
        raise HTTPException(status_code=400, detail=f"Datenpunkt {body.id} gibt es im IP1 nicht")
    if not luxor.set(dp, body.value):
        raise HTTPException(status_code=502, detail=f"LUXORliving hat den Befehl abgelehnt ({luxor.last_write})")
    return {"ok": True}


@app.post("/api/luxor/central-off")
def luxor_central_off(p=Depends(person)):
    return central_off(p)


# ---------------------------------------------------------------- Einrichtungsseite
import setup_web  # noqa: E402

# ---------------------------------------------------------------- Mitteilungen (Apple Push) + Wächter
import push as _push  # noqa: E402
import notifier as _notifier  # noqa: E402

push = _push.Push(lambda: hub_config.get("push") or {})
miele.push = push
updater = _updater.Updater(lambda: hub_config.get("update.mode"), push, VERSION)

import lgthinq as _lgthinq  # noqa: E402

lg = _lgthinq.LGThinQ(lambda: hub_config.get("lgthinq"), lambda ch: hub_config.update({"lgthinq": ch}), push)
smartstart.lg = lg              # Auto-Start auch für LG (nur nach Bestätigung in der App)

notifier = _notifier.Notifier(push, homeconnect, smartstart, lambda: hub_config.get("evcc.url"),
                              lambda period, d: energy_history.summary(period, d, _prices()))
notifier.report_fn = lambda month: _report.month_report(energy_history, _prices(), month)
notifier.plan_fn = lambda: _planner.plan(_evcc_state(), energy_history, _prices(),
                                         extra=[_planner.VACUUM] if globals().get("vacuum") is not None and vacuum.configured and vacuum.status else [])


def _all_apps():
    out = list(homeconnect.list()) if homeconnect.auth.ready else []
    try:
        out += miele.list()
    except Exception:
        pass
    out += lg.list()
    return out


notifier.apps_fn = _all_apps


class PushRegister(BaseModel):
    token: str
    env: str = "production"
    prefs: dict | None = None


@app.post("/api/push/register")
def push_register(body: PushRegister, p=Depends(person)):
    """App meldet ihr Geräte-Token an (bei jedem Start) – Mitteilungen gehen an dieses iPhone."""
    try:
        d = push.register(p, body.token, body.env, body.prefs)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"configured": push.configured, "prefs": d["prefs"]}


@app.put("/api/push/prefs")
def push_prefs(body: PushRegister, p=Depends(person)):
    try:
        d = push.set_prefs(p, body.token, body.prefs or {})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"configured": push.configured, "prefs": d["prefs"]}


@app.get("/api/push")
def push_status(p=Depends(person)):
    return {"configured": push.configured, "error": push.last_error}


# ---------------------------------------------------------------- Wetterstation (KNX über das LUXOR IP1)
# Das IP1 legt die Wetterstation auf feste REST-Datenpunkte 1–12 (geprüft am IP1 mit „Wetterstation 1“).
_WEATHER_DP = {"wind": 1, "windAlarm1": 2, "windAlarm2": 3, "temperature": 4, "frost": 5, "rain": 6,
               "lux1": 7, "lux2": 8, "lux3": 9, "lux4": 10, "dusk1": 11, "dusk2": 12}
_weather = {"at": 0.0, "data": None}


@app.get("/api/weather")
def weather(p=Depends(person)):
    """Außentemperatur, Wind, Regen, Helligkeit der KNX-Wetterstation (30 s zwischengespeichert)."""
    if hub_config.get("backend") != "luxor":
        return {"available": False}
    if time.time() - _weather["at"] > 30 or _weather["data"] is None:
        vals = {}
        for k, dp in _WEATHER_DP.items():
            try:
                vals[k] = luxor.get(dp)
            except Exception:
                vals[k] = None
        if vals.get("temperature") is None and vals.get("wind") is None:
            return {"available": False}
        wind_kn = float(vals["wind"]) if isinstance(vals.get("wind"), (int, float)) else None
        lux = [v for v in (vals.get("lux1"), vals.get("lux2"), vals.get("lux3"), vals.get("lux4")) if isinstance(v, (int, float))]
        _weather["data"] = {
            "available": True,
            "temperature": vals.get("temperature"),
            # Die Wetterstation liefert Knoten (KNX-App zeigt „kn“, Abgleich mit Open-Meteo bestätigt das).
            # "wind" bleibt für ältere Apps in m/s, dazu Knoten und km/h direkt.
            "wind": round(wind_kn * 0.514444, 2) if wind_kn is not None else None,
            "windKnots": round(wind_kn, 1) if wind_kn is not None else None,
            "windKmh": round(wind_kn * 1.852, 1) if wind_kn is not None else None,
            "windAlarm": bool(vals.get("windAlarm1") or vals.get("windAlarm2")),
            "rain": bool(vals.get("rain")),
            "frost": bool(vals.get("frost")),
            "lux": max(lux) if lux else None,               # hellste Seite
            "luxSides": lux,
            "dusk": bool(vals.get("dusk1") or vals.get("dusk2")),
        }
        _weather["at"] = time.time()
    return _weather["data"]


# ---------------------------------------------------------------- Wetter-Vorhersage, Regen-Nowcast, DWD-Warnungen
import forecast as _forecast  # noqa: E402

forecast = _forecast.Forecast(lambda: hub_config.get("location"), push)


@app.get("/api/weather/forecast")
def weather_forecast(p=Depends(person)):
    """Vorhersage (48 h stündlich, 7 Tage, Regen je 15 min), Gewitter-Risiko und aktive DWD-Warnungen."""
    return forecast.forecast()


@app.get("/api/weather/precip")
def weather_precip(p=Depends(person)):
    """Niederschlags-Raster (ICON, stündlich 48 h) – Verlängerung des Regenradars."""
    try:
        return forecast.precip_grid()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Regenvorhersage: {e}")


import geo_ref as _geo_ref  # noqa: E402


def _weather_grids_warm():
    """Wind-, Regen-Raster und Kartenlinien im Hintergrund aktuell halten – die App muss nie 20 s warten."""
    time.sleep(45)
    while True:
        for fn in (forecast.wind_grid, forecast.precip_grid):
            try:
                fn()
            except Exception as e:
                print(f"[WETTER] Raster: {e}", flush=True)
        try:
            loc = hub_config.get("location") or {}
            if loc.get("lat") is not None:
                _geo_ref.lines(float(loc["lat"]), float(loc["lon"]))
        except Exception as e:
            print(f"[WETTER] Karte: {e}", flush=True)
        time.sleep(3 * 3600 + 60)


threading.Thread(target=_weather_grids_warm, daemon=True).start()


@app.get("/api/weather/geo")
def weather_geo(p=Depends(person)):
    """Flüsse, Seen und Grenzen um das Haus (Natural Earth) für Radar- und Windkarte."""
    loc = hub_config.get("location") or {}
    lat, lon = loc.get("lat"), loc.get("lon")
    if lat is None:
        raise HTTPException(status_code=400, detail="Standort fehlt")
    return _geo_ref.lines(float(lat), float(lon))


@app.get("/api/weather/wind")
def weather_wind(p=Depends(person)):
    """Windkarte: Raster um das Haus (Knoten), 48 h stündlich."""
    try:
        return forecast.wind_grid()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Windkarte: {e}")


@app.get("/api/weather/alerts")
def weather_alerts(p=Depends(person)):
    return {"alerts": forecast.alerts()}


# ---------------------------------------------------------------- Verbraucher (gelernt aus Schaltvorgängen)
import consumers as _consumers  # noqa: E402

consumers = _consumers.Consumers(lambda: hub_config.get("evcc.url"), energy_history)


def _all_lights():
    h = home()
    if h is None:
        return {}
    return {did: d for did, d in devices.device_index(structure()).items() if d.get("kind") in ("light", "dimmer")}


def _light_states(ids):
    h = home()
    return h.states(ids) if h is not None else {}


consumers.watch(_all_lights, _light_states)     # Schalten am Wandtaster (LUXOR/IP1/KNX) mitlernen

import appliance_learn as _alearn  # noqa: E402


def _learn_sources():
    """Alles, dessen An/Aus der Hub sieht: Hausgeräte (Home Connect, Miele, LG), Wärmepumpe, Klimageräte."""
    out, apps = [], []
    try:
        if homeconnect.auth.ready:
            apps += list(homeconnect.list())
    except Exception:
        pass
    for src in (globals().get("miele"), globals().get("lg")):
        try:
            if src is not None:
                apps += src.list()
        except Exception:
            pass
    for a in apps:
        typ = _alearn.TYPES.get(a.get("type")) or _alearn.TYPES.get(a.get("typeText"))
        if not typ or not a.get("connected", True):
            continue
        out.append({"id": a["id"], "name": _smartstart.label(a), "type": typ, "brand": a.get("brand"),
                    "on": a.get("state") == "Run", "program": a.get("program"),
                    "meterKWh": a.get("energyKWh") if a.get("brand") == "Miele" else None})
    hp = globals().get("heatpump")
    if hp is not None and hp.configured and hp.data and hp.data.get("compressor") is not None:
        out.append({"id": "heatpump", "name": "Wärmepumpe", "type": "heatpump", "on": bool(hp.data["compressor"]),
                    "knownW": hp.power_w(), "learn": False})         # lernt selbst (heatpump.py), hier nur herausrechnen
    try:
        for u in daikin.units or []:
            if u.get("online", True):
                out.append({"id": "daikin:" + str(u["id"]), "name": u.get("name") or "Klimagerät", "type": "climate",
                            "brand": "Daikin", "on": bool(u.get("on"))})
    except Exception:
        pass
    return out


appliances_learned = _alearn.ApplianceLearner(lambda: list(consumers.buf), _learn_sources)
smartstart.learner = appliances_learned


@app.get("/api/consumers")
def consumers_report(p=Depends(person)):
    """Grundlast, gelernter Verbrauch je Licht und was davon gerade an ist."""
    ids = list(consumers.data.keys())
    states, home_now = {}, None
    try:
        if ids:
            states = need_home().states(ids)
    except Exception:
        pass
    if consumers.buf:
        home_now = consumers.buf[-1][1]
    rep = consumers.report(states, home_now)
    _add_appliance_consumers(rep)
    _add_learned_appliances(rep)
    return rep


def _add_learned_appliances(rep):
    """Gelernte Hausgeräte, Klimageräte und Wärmepumpe dazu (seit 2.46). Miele-Einträge werden ergänzt, nicht doppelt."""
    try:
        sources = {s["id"]: s for s in _learn_sources()}
    except Exception:
        sources = {}
    have = {d["id"]: d for d in rep["devices"]}
    for item in appliances_learned.report(sources):
        old = have.get(item["id"])
        if old is not None:                        # Miele: Gerät misst selbst, gelernte Werte ergänzen
            old.update({k: v for k, v in item.items() if k not in ("nowWatts", "on", "name") and v is not None})
            continue
        rep["devices"].append(item)
        rep["knownNow"] = round((rep.get("knownNow") or 0) + item["nowWatts"])
        if rep.get("rest") is not None:
            rep["rest"] = round(rep["rest"] - item["nowWatts"])
    hp = globals().get("heatpump")
    if hp is not None and hp.configured and hp.power_w():
        on = bool((hp.data or {}).get("compressor"))
        now = hp.power_w() if on else 0
        rep["devices"].append({"id": "heatpump", "name": "Wärmepumpe", "kind": "appliance", "type": "heatpump",
                               "watts": hp.power_w(), "samples": len(hp.eff.get("samples") or []), "on": on,
                               "nowWatts": now, "learnedFrom": "Verdichter an/aus",
                               "confidence": _alearn.ApplianceLearner.confidence({"steps": hp.eff.get("samples") or []})})
        rep["knownNow"] = round((rep.get("knownNow") or 0) + now)
        if rep.get("rest") is not None:
            rep["rest"] = round(rep["rest"] - now)
    rep["appliances"] = {"learning": dict(appliances_learned.stats),
                         "running": [r.get("name") for r in appliances_learned.runs.values()]}
    rep["devices"].sort(key=lambda x: -(x.get("watts") or 0))


def _add_appliance_consumers(rep):
    """Miele-Geräte mit Verbrauchsmessung (ecoFeedback): laufendes Programm = kWh bisher, mittlere Leistung."""
    try:
        apps = miele.list()
    except Exception:
        return
    for a in apps:
        kwh = a.get("energyKWh")
        if not isinstance(kwh, (int, float)) or a.get("type") is None:
            continue
        running = a.get("state") == "Run"
        el = a.get("elapsed") or 0
        avg = kwh * 1000 / (el / 3600) if running and el >= 300 and kwh > 0 else 0
        now = round(avg) if running else 0
        rep["devices"].append({"id": a["id"], "name": _smartstart.label(a), "kind": "appliance", "brand": "Miele",
                               "watts": round(avg), "samples": 0, "on": running, "nowWatts": now,
                               "programKWh": round(kwh, 2), "waterL": a.get("waterL")})
        rep["knownNow"] = round((rep.get("knownNow") or 0) + now)
        if rep.get("rest") is not None:
            rep["rest"] = round(rep["rest"] - now)
    rep["devices"].sort(key=lambda x: -(x.get("watts") or 0))


# ---------------------------------------------------------------- Erzeuger (je Wechselrichter: jetzt, Spitze heute, Rekord)
import producers as _producers  # noqa: E402

producers = _producers.Producers(energy_history)


@app.get("/api/producers")
def producers_report(p=Depends(person)):
    """Je PV-Quelle aus evcc: aktuelle Leistung, Spitze heute (mit Uhrzeit), kWh heute und Rekord-Spitze."""
    s = _evcc_state()
    s = s.get("result", s)
    sites = hub_config.get("evcc.sites", {}) or {}
    pv = [dict(x, site="other" if sites.get(x.get("title") or "") == "other" else "house")
          for x in (s.get("pv") or []) if isinstance(x, dict)]
    if not pv and s.get("pvPower") is not None:
        pv = [{"name": "pv", "title": "PV", "power": s.get("pvPower"), "site": "house"}]
    return producers.report(pv)


# ---------------------------------------------------------------- Auto laden (evcc-Ladepunkte steuern)
class CarMode(BaseModel):
    mode: str                         # off | now | minpv | pv


class CarPlan(BaseModel):
    soc: int                          # Ziel in %
    time: float                       # Unix-Zeit „fertig bis"


class CarLimit(BaseModel):
    soc: int                          # Ladegrenze in % (evcc „limitSoc“, nur zur Laufzeit – keine Konfiguration)


def _evcc_post(path, method="POST"):
    url = (hub_config.get("evcc.url") or "").rstrip("/")
    if not url:
        raise HTTPException(status_code=409, detail="evcc ist nicht eingerichtet")
    try:
        r = requests.request(method, url + path, timeout=8)
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"evcc nicht erreichbar: {e}")
    if r.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"evcc: {r.text[:160]}")
    return {"ok": True}


@app.post("/api/car/{lp}/mode")
def car_mode(lp: int, body: CarMode, p=Depends(can_edit)):
    if body.mode not in ("off", "now", "minpv", "pv"):
        raise HTTPException(status_code=400, detail="Modus: off, now, minpv oder pv")
    return _evcc_post(f"/api/loadpoints/{lp + 1}/mode/{body.mode}")


@app.post("/api/car/{lp}/plan")
def car_plan(lp: int, body: CarPlan, p=Depends(can_edit)):
    """Ladeplan „bis Uhrzeit X %“ – evcc lädt dafür in den günstigsten/sonnigsten Stunden."""
    if not 10 <= body.soc <= 100:
        raise HTTPException(status_code=400, detail="Ziel zwischen 10 und 100 %")
    st = _evcc_state()
    st = st.get("result", st)
    lps = st.get("loadpoints") or []
    if lp >= len(lps):
        raise HTTPException(status_code=404, detail="Ladepunkt nicht gefunden")
    ts = datetime.fromtimestamp(body.time, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    vehicle = lps[lp].get("vehicleName")
    if vehicle:
        return _evcc_post(f"/api/vehicles/{vehicle}/plan/soc/{body.soc}/{ts}")
    raise HTTPException(status_code=400, detail="Kein Fahrzeug am Ladepunkt erkannt – Fahrzeug in evcc anlegen")


def _loadpoint(lp):
    st = _evcc_state()
    lps = st.get("result", st).get("loadpoints") or []
    if lp >= len(lps):
        raise HTTPException(status_code=404, detail="Ladepunkt nicht gefunden")
    return lps[lp]


@app.delete("/api/car/{lp}/plan")
def car_plan_delete(lp: int, p=Depends(can_edit)):
    """Ladeplan löschen (evcc-Laufzeit-API)"""
    vehicle = _loadpoint(lp).get("vehicleName")
    if not vehicle:
        raise HTTPException(status_code=400, detail="Kein Fahrzeug am Ladepunkt erkannt")
    return _evcc_post(f"/api/vehicles/{vehicle}/plan/soc", method="DELETE")


@app.post("/api/car/{lp}/limit")
def car_limit(lp: int, body: CarLimit, p=Depends(can_edit)):
    """Ladegrenze („bis X % laden“) – evcc-Laufzeit-API, ändert keine evcc-Konfiguration."""
    if not 20 <= body.soc <= 100:
        raise HTTPException(status_code=400, detail="Grenze zwischen 20 und 100 %")
    _loadpoint(lp)
    return _evcc_post(f"/api/loadpoints/{lp + 1}/limitsoc/{body.soc}")


# ---------------------------------------------------------------- Roborock-Saugroboter + Anwesenheit
import roborock_vac as _roborock  # noqa: E402
import kobold_vac as _kobold  # noqa: E402
import vacuums as _vacuums  # noqa: E402

roborock = _roborock.Vacuum(push)
kobold = _kobold.Kobold(push)
vacuum = _vacuums.Vacuums(roborock, kobold)       # Roborock + Vorwerk Kobold in einer Liste (ab Hub 2.57)


# Vorwerk-Anmeldung direkt aus der App (ab Hub 2.59) – nur Besitzer; gleicher Ablauf wie auf der Einrichtungsseite
class KoboldEmail(BaseModel):
    email: str


class KoboldCode(BaseModel):
    code: str


@app.get("/api/vacuum-account/kobold")
def kobold_account(p=Depends(owner)):
    return {"configured": kobold.configured, "email": kobold.state.get("email") or "", "error": kobold.error,
            "robots": [{"id": d, "name": r.get("name"), "model": r.get("model")} for d, r in kobold.robots.items()]}


@app.post("/api/vacuum-account/kobold/code")
def kobold_account_code(body: KoboldEmail, p=Depends(owner)):
    try:
        kobold.request_code(body.email)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Vorwerk: {e}")
    return {"ok": True}


@app.post("/api/vacuum-account/kobold/login")
def kobold_account_login(body: KoboldCode, p=Depends(owner)):
    try:
        kobold.login(body.code)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Vorwerk: {e}")
    print(f"[KOBOLD] {p['name']}: angemeldet ({len(kobold.robots)} Roboter)", flush=True)
    return kobold_account(p)


@app.delete("/api/vacuum-account/kobold")
def kobold_account_logout(p=Depends(owner)):
    kobold.logout()
    return {"ok": True}


@app.get("/api/vacuum")
def vacuum_list(p=Depends(person)):
    return vacuum.list()


class VacuumCommand(BaseModel):
    action: str                     # start | pause | stop | dock | find | rooms | fan | water | route | mode | wash | empty | dry
    value: dict | str | bool | None = None


@app.post("/api/vacuum/{duid}")
def vacuum_command(duid: str, body: VacuumCommand, p=Depends(person)):
    try:
        vacuum.command(duid, body.action, body.value)
    except KeyError:
        raise HTTPException(status_code=404, detail="Saugroboter unbekannt")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Saugroboter: {e}")
    print(f"[ROBOROCK] {p['name']}: {body.action} {body.value or ''}", flush=True)
    return {"ok": True}


class AutoAway(BaseModel):
    on: bool


# ---------------------------------------------------------------- Wärmepumpe (Luxtronik, nur lesen)
import heatpump as _heatpump  # noqa: E402

heatpump = _heatpump.HeatPump(lambda: hub_config.get("heatpump.host") or "",
                               house_power_fn=lambda: list(consumers.buf))


import sunbuffer as _sunbuffer  # noqa: E402


def _evcc_state_safe():
    try:
        return _evcc_state()
    except HTTPException:
        return {}


sunbuffer = _sunbuffer.SunBuffer(heatpump, _evcc_state_safe, forecast,
                                 lambda d, rising: _scenes._sun_time(d, rising=rising), _prices)


@app.get("/api/heatpump/sunbuffer")
def heatpump_sunbuffer(p=Depends(person)):
    """Sonnenpuffer-Simulation: nur Auswertung, es wird nichts an der Wärmepumpe geschaltet."""
    return sunbuffer.report()


@app.get("/api/heatpump")
def heatpump_state(p=Depends(person)):
    return heatpump.state()


@app.get("/api/heatpump/settings")
def heatpump_settings(p=Depends(person)):
    try:
        return heatpump.settings()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Wärmepumpe: {e}")


class HeatPumpWrite(BaseModel):
    what: str                      # hotWaterTarget | heatingMode | hotWaterMode
    value: float


@app.put("/api/heatpump/settings")
def heatpump_write(body: HeatPumpWrite, p=Depends(can_edit)):
    """Nur Besitzer/Vollzugriff; die App fragt vorher nach."""
    try:
        return heatpump.write(body.what, body.value, by=p["name"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Wärmepumpe: {e}")


@app.get("/api/heatpump/history")
def heatpump_history(hours: int = 24, p=Depends(person)):
    return {"samples": heatpump.hist(max(1, min(hours, 168)))}


# ---------------------------------------------------------------- Live Activities (Sperrbildschirm / Dynamic Island)
import liveactivity as _liveactivity  # noqa: E402

@app.get("/api/lg/{did}")
def lg_detail(did: str, p=Depends(person)):
    try:
        return lg.detail(did)
    except KeyError:
        raise HTTPException(status_code=404, detail="LG-Gerät unbekannt")


class _MieleAndLG:
    """Live-Aktivitäten: Miele- und LG-Geräte zusammen (gleiches Format)"""
    def list(self):
        return miele.list() + lg.list()


liveactivities = _liveactivity.LiveActivities(
    push, lambda: _liveactivity.collect(homeconnect, _MieleAndLG(), vacuum, _evcc_state))


@app.post("/api/liveactivity/register")
def liveactivity_register(body: dict, p=Depends(person)):
    """App meldet Push-to-Start- bzw. Aktualisierungs-Token ihrer Live Activities."""
    return liveactivities.register(body)


@app.get("/api/vacuum/{duid}/map")
def vacuum_map(duid: str, fresh: bool = False, p=Depends(person)):
    """Karte des Saugroboters: PNG (base64), Räume mit Farbe/Rechteck, Roboter- und Stationsposition."""
    try:
        return vacuum.map(duid, fresh=fresh)
    except KeyError:
        raise HTTPException(status_code=404, detail="Saugroboter unbekannt")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Karte: {e}")


class VacuumZones(BaseModel):
    zones: list[list[float]]           # je Zone x0, y0, x1, y1 im Kartenbild (0…1)
    repeat: int = 1
    dryRun: bool = False               # nur umrechnen und anzeigen, nichts senden


@app.post("/api/vacuum/{duid}/zones")
def vacuum_zones(duid: str, body: VacuumZones, p=Depends(person)):
    """Zonen-Reinigung: Rechtecke aus der App in Roboter-Koordinaten umrechnen und starten (App fragt vorher)."""
    try:
        payload = vacuum.zone_payload(duid, body.zones, body.repeat)
        if body.dryRun:
            return {"ok": True, "dryRun": True, "zones": payload}
        vacuum.command(duid, "zone", {"zones": payload})
    except KeyError:
        raise HTTPException(status_code=404, detail="Saugroboter unbekannt")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Saugroboter: {e}")
    print(f"[ROBOROCK] {p['name']}: Zonen {payload}", flush=True)
    return {"ok": True, "zones": payload}


@app.put("/api/vacuum/auto-away")
def vacuum_auto_away(body: AutoAway, p=Depends(can_edit)):
    vacuum.set_auto_away(body.on)
    return {"ok": True, "autoAway": body.on}


# ---------------------------------------------------------------- Mammotion-Mähroboter
import mower as _mower  # noqa: E402

mower = _mower.Mower(push, rain_soon_fn=forecast.rain_soon, storm_fn=forecast.storm_soon)


@app.get("/api/mower")
def mower_list(p=Depends(person)):
    return mower.list()


class MowerCommand(BaseModel):
    action: str                     # start (value = Aufgaben-ID) | pause | resume | dock | cancel | blade (value = mm)
    value: str | int | None = None


@app.get("/api/mower/{name}/map")
def mower_map(name: str, p=Depends(person)):
    try:
        return mower.map(name)
    except KeyError:
        raise HTTPException(status_code=404, detail="Mähroboter unbekannt")


class MapOffset(BaseModel):
    north: float = 0.0              # Meter, + = nach Norden
    east: float = 0.0               # Meter, + = nach Osten
    rotate: float = 0.0             # Grad, + = im Uhrzeigersinn um die Kartenmitte


@app.put("/api/mower/{name}/offset")
def mower_offset(name: str, body: MapOffset, p=Depends(can_edit)):
    try:
        return mower.set_offset(name, body.north, body.east, body.rotate)
    except KeyError:
        raise HTTPException(status_code=404, detail="Mähroboter unbekannt")


@app.post("/api/mower/{name}")
def mower_command(name: str, body: MowerCommand, p=Depends(can_edit)):
    try:
        mower.command(name, body.action, body.value)
    except KeyError:
        raise HTTPException(status_code=404, detail="Mähroboter unbekannt")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Mähroboter: {e}")
    print(f"[MAMMOTION] {p['name']}: {body.action} {body.value or ''}", flush=True)
    return {"ok": True}


class RainGuard(BaseModel):
    on: bool


@app.put("/api/mower/rain-guard")
def mower_rain_guard(body: RainGuard, p=Depends(can_edit)):
    mower.set_rain_guard(body.on)
    return {"ok": True, "rainGuard": body.on}


_PRESENCE_FILE = os.path.join(hub_config.DATA_DIR, "presence.json")
try:                                 # person_id → (zuhause?, Zeitpunkt) – meldet die App bei Ankommen/Wegfahren
    with open(_PRESENCE_FILE) as _f:
        _presence = {k: tuple(v) for k, v in json.load(_f).items()}
except (OSError, ValueError):
    _presence = {}


def someone_home():
    """True = jemand zuhause, False = alle weg, None = unbekannt (noch keine Meldungen der App)"""
    recent = [h for h, t in _presence.values() if time.time() - t < 7 * 86400]
    return any(recent) if recent else None


class Presence(BaseModel):
    home: bool
    note: str | None = None      # z. B. „Tor automatisch geöffnet“ / „Nicht automatisch: …“ (fürs Nachvollziehen)
    build: str | None = None


@app.post("/api/presence")
def presence(body: Presence, p=Depends(person)):
    print(f"[ANWESENHEIT] {p['name']}: {'da' if body.home else 'weg'}"
          + (f" – {body.note[:300]}" if body.note else "") + (f" (App {body.build[:20]})" if body.build else ""), flush=True)
    _presence[p["id"]] = (body.home, time.time())
    try:
        with open(_PRESENCE_FILE + ".tmp", "w") as f:
            json.dump(_presence, f)
        os.replace(_PRESENCE_FILE + ".tmp", _PRESENCE_FILE)
    except OSError:
        pass
    all_away = someone_home() is False
    vacuum.on_presence(all_away)
    return {"ok": True, "allAway": all_away}


# ---------------------------------------------------------------- Ankommen: gemeinsame Regeln fürs ganze Haus
# Zufahrt (Richtung/Breite) und „vorher mindestens weg“ gelten für alle iPhones im Haushalt –
# einmal eingestellt (Besitzer/Vollzugriff), alle Apps holen sie sich. Nichts davon löst selbst etwas aus.
_ARRIVAL_FILE = os.path.join(hub_config.DATA_DIR, "arrival-rules.json")


class ArrivalRules(BaseModel):
    approachBearing: float | None = None
    approachWidth: float = 360     # Standard: voller Kreis (aus jeder Richtung)
    minAwayMeters: float = 500
    # Ankommen-Tor fürs ganze Haus (Geräte-ID, "" = keins). Wird HIER festgelegt, nicht je iPhone –
    # so kann kein Handy aus Versehen die Haustür („Door“) oder Start/Stop wählen (10.11.: Jos iPhone öffnete die Door).
    gate: str | None = None
    # Ankommen-Szene fürs ganze Haus (ab 2.63.0; "" = keine) + eigene Szene bei Dunkelheit ("" = wie oben).
    # Szenen mit Tor/Tür sind nicht erlaubt – das Tor öffnet nur das Ankommen-Tor oben.
    scene: str | None = None
    darkScene: str | None = None


def _default_arrival_gate():
    """Noch nie festgelegt → „Tor außen öffnen“ (Tor Süd seit 20.11., immer nur AUF – nie Start/Stop)."""
    sg = globals().get("smart_gates")
    try:
        g = (sg.gates() if sg is not None else {}).get("sued") or {}
        return g.get("open") or ""
    except Exception:
        return ""


def _arrival_rules():
    try:
        with open(_ARRIVAL_FILE) as f:
            raw = json.load(f)
        r = ArrivalRules(**raw).model_dump()
    except (OSError, ValueError, TypeError):
        raw, r = {}, ArrivalRules().model_dump()
    if not isinstance(raw, dict) or raw.get("gate") is None:
        r["gate"] = _default_arrival_gate()
    r["scene"] = r.get("scene") or ""                 # nie festgelegt → keine Szene
    r["darkScene"] = r.get("darkScene") or ""
    return r


def _scene_by_id(sid):
    return next((x for x in scenes.scenes if x.get("id") == sid), None) if sid else None


def _scene_has_gate(s):
    """Enthält die Szene ein Tor/eine Tür? (Geräteart gate oder Tor-ID gate:…)"""
    try:
        idx = devices.device_index(structure())
    except Exception:
        idx = {}
    for a in s.get("actions", []):
        did = _scenes.Scenes._did(a)
        if did.startswith("gate:") or (idx.get(did) or {}).get("kind") == "gate":
            return True
    return False


def _arrival_gate():
    """(Geräte-ID, Gerät) des Ankommen-Tors – oder (None, None)."""
    gid = _arrival_rules().get("gate") or ""
    if not gid:
        return None, None
    try:
        d = devices.device_index(structure()).get(gid)
    except Exception:
        d = None
    if not d or d.get("kind") != "gate":
        return None, None
    return gid, d


@app.get("/api/arrival/rules")
def arrival_rules_get(p=Depends(person)):
    r = _arrival_rules()
    gid, d = _arrival_gate()
    r["gate"] = gid or ""
    r["gateName"] = d["name"] if d else None
    for k in ("scene", "darkScene"):
        sc = _scene_by_id(r[k])
        if r[k] and not sc:
            r[k] = ""                                 # Szene inzwischen gelöscht
        r[k + "Name"] = sc.get("name") if sc else None
    return r


@app.post("/api/arrival/scene")
def arrival_scene_run(p=Depends(person)):
    """Beim Ankommen: der Hub startet SEINE Ankommen-Szene (bei Dunkelheit die Dunkel-Szene, falls festgelegt)."""
    r = _arrival_rules()
    dark = _is_dark()
    sid = (r["darkScene"] if dark and r["darkScene"] else "") or r["scene"]
    sc = _scene_by_id(sid)
    if not sc:
        raise HTTPException(status_code=404, detail="Keine Ankommen-Szene festgelegt")
    try:
        res = scenes.run(sid, "start", allow_gates=False)   # nie ein Tor über die Ankommen-Szene
    except KeyError:
        raise HTTPException(status_code=404, detail="Szene nicht gefunden")
    print(f"[ANKOMMEN] {p['name']}: Szene „{sc.get('name')}“" + (" (dunkel)" if dark else ""), flush=True)
    return {**res, "scene": sid, "name": sc.get("name"), "dark": dark}


@app.post("/api/arrival/gate")
def arrival_gate_open(p=Depends(person)):
    """Beim Ankommen: der Hub öffnet SEIN Ankommen-Tor (die App schickt nur diesen Befehl)."""
    gid, d = _arrival_gate()
    if not gid:
        print(f"[ANKOMMEN] {p['name']}: kein Ankommen-Tor festgelegt – nichts geöffnet", flush=True)
        raise HTTPException(status_code=404, detail="Kein Ankommen-Tor festgelegt")
    if not perms(p)["restricted"]:
        raise HTTPException(status_code=403, detail="Als Gast nicht erlaubt")
    if pedestrian.busy():
        raise HTTPException(status_code=409, detail="Fußgänger-Ablauf läuft gerade – bitte warten")
    try:
        need_home().command(gid, {"trigger": True})
    except Exception as e:
        print(f"[ANKOMMEN] {p['name']}: {d['name']} fehlgeschlagen: {e}", flush=True)
        raise HTTPException(status_code=502, detail=str(e))
    print(f"[ANKOMMEN] {p['name']}: {d['name']} geöffnet (Ankommen-Tor vom Hub)", flush=True)
    return {"ok": True, "gate": gid, "name": d["name"]}


@app.put("/api/arrival/rules")
def arrival_rules_put(body: ArrivalRules, p=Depends(can_edit)):
    old = _arrival_rules()
    r = body.model_dump()
    if "gate" not in body.model_fields_set or r["gate"] is None:
        r["gate"] = old.get("gate") or ""          # ältere Apps schicken kein Tor mit → beibehalten
    elif r["gate"]:
        d = devices.device_index(structure()).get(r["gate"])
        if not d or d.get("kind") != "gate":
            raise HTTPException(status_code=400, detail="Kein Tor")
    for k in ("scene", "darkScene"):
        if k not in body.model_fields_set or r[k] is None:
            r[k] = old.get(k) or ""                   # ältere Apps schicken keine Szene mit → beibehalten
        elif r[k]:
            sc = _scene_by_id(r[k])
            if not sc:
                raise HTTPException(status_code=400, detail="Szene nicht gefunden")
            if _scene_has_gate(sc):
                raise HTTPException(status_code=400, detail="Szene enthält ein Tor oder eine Tür")
    if r["approachBearing"] is not None:
        r["approachBearing"] = float(r["approachBearing"]) % 360
    r["approachWidth"] = min(360.0, max(20.0, float(r["approachWidth"])))
    r["minAwayMeters"] = min(5000.0, max(100.0, float(r["minAwayMeters"])))
    with open(_ARRIVAL_FILE + ".tmp", "w") as f:
        json.dump(r, f)
    os.replace(_ARRIVAL_FILE + ".tmp", _ARRIVAL_FILE)
    print(f"[ANWESENHEIT] {p['name']}: Zufahrt fürs Haus {r}", flush=True)
    return r


# ---------------------------------------------------------------- Saugroboter-Zeitpläne
import vacuum_schedule as _vacuum_schedule  # noqa: E402

vacuum_schedules = _vacuum_schedule.VacuumSchedules(vacuum, push, someone_home)

# ---------------------------------------------------------------- Saugen, wenn alle weg sind (alle Roboter, ab Hub 2.58)
import away_clean as _away_clean  # noqa: E402

away_clean = _away_clean.AwayClean(vacuum, push, someone_home, vacuum_schedules,
                                   legacy_on=any(v.configured and v.state.get("auto_away") for v in (roborock, kobold)))
vacuum.away = away_clean


@app.get("/api/vacuum/away")
def vacuum_away_get(p=Depends(person)):
    return away_clean.get()


@app.put("/api/vacuum/away")
def vacuum_away_set(body: dict, p=Depends(can_edit)):
    try:
        return away_clean.set(body, by=p["name"])
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/vacuum/schedules")
def vacuum_schedules_list(p=Depends(person)):
    try:
        app = vacuum.app_timers()
    except Exception:
        app = []
    return {"schedules": vacuum_schedules.list(), "presenceKnown": someone_home() is not None, "appTimers": app}


@app.post("/api/vacuum/schedules")
def vacuum_schedules_save(body: dict, p=Depends(can_edit)):
    try:
        return vacuum_schedules.upsert(body, by=p["name"])
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/vacuum/schedules/{sid}")
def vacuum_schedules_delete(sid: str, p=Depends(can_edit)):
    vacuum_schedules.delete(sid)
    return {"ok": True}


@app.post("/api/vacuum/schedules/{sid}/skip")
def vacuum_schedules_skip(sid: str, p=Depends(person)):
    try:
        return vacuum_schedules.skip_next(sid, by=p["name"])
    except KeyError:
        raise HTTPException(status_code=404, detail="Zeitplan unbekannt")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ---------------------------------------------------------------- Urlaubsmodus (Lichtsimulation)
import vacation as _vacation  # noqa: E402

vacation = _vacation.Vacation(home, lambda d: _scenes._sun_time(d, rising=False), push)


# ---------------------------------------------------------------- Zentral aus: Zeitplan (wie bei Szenen)
central_schedule = _scenes.CentralOffSchedule(
    home, push,
    guard_fn=lambda: "Panik-Modus aktiv – Aus-Befehle wirken nicht" if panic_read() else None,
    busy_fn=lambda: pedestrian.busy())
scenes.central = central_schedule


@app.get("/api/home/central-off/schedule")
def central_schedule_get(p=Depends(person)):
    return central_schedule.get()


@app.put("/api/home/central-off/schedule")
async def central_schedule_put(request: Request, p=Depends(can_edit)):
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Ungültiger Zeitplan")
    try:
        return central_schedule.update(body, p["name"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/home/central-off/schedule/test")
def central_schedule_test(p=Depends(can_edit)):
    """Genau das, was der Zeitplan macht (nur Lichter/Dimmer, die an sind) – jetzt sofort."""
    return central_schedule.run(f"Test ({p['name']})")


# ---------------------------------------------------------------- Nachtabsenkung je Raum (Heizung)
import nightheat as _nightheat  # noqa: E402

nightheat = _nightheat.NightHeat(home, structure, push, evcc_fn=_evcc_state_safe,
                                 sunset_fn=lambda d: _scenes._sun_time(d, rising=False))


@app.get("/api/heating/night")
def nightheat_get(p=Depends(person)):
    return nightheat.get()


@app.put("/api/heating/night/{fid:path}")
async def nightheat_put(fid: str, request: Request, p=Depends(person)):
    if not perms(p)["climate"]:
        raise HTTPException(status_code=403, detail="Als Gast nicht erlaubt")
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Ungültige Einstellung")
    try:
        return nightheat.update(fid, body, p["name"])
    except KeyError:
        raise HTTPException(status_code=404, detail="Heizung unbekannt")
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/vacation")
def vacation_get(p=Depends(person)):
    return vacation.status()


@app.put("/api/vacation")
async def vacation_put(request: Request, p=Depends(can_edit)):
    try:
        return vacation.set(await request.json(), by=p.get("name", ""))
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=400, detail=str(e))


# ---------------------------------------------------------------- Wartung (Erinnerungen)
import maintenance as _maintenance  # noqa: E402

maintenance = _maintenance.Maintenance(push, vacuum_fn=lambda: vacuum.status if vacuum.configured else {})


@app.get("/api/maintenance")
def maintenance_list(p=Depends(person)):
    return maintenance.list()


@app.post("/api/maintenance")
async def maintenance_add(request: Request, p=Depends(can_edit)):
    b = await request.json()
    try:
        return maintenance.add(b.get("title"), b.get("days") or 0, b.get("icon"), b.get("last"))
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.put("/api/maintenance/{iid}")
async def maintenance_update(iid: str, request: Request, p=Depends(can_edit)):
    try:
        return maintenance.update(iid, await request.json())
    except KeyError:
        raise HTTPException(status_code=404, detail="Aufgabe unbekannt")
    except (ValueError, TypeError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/maintenance/{iid}/done")
def maintenance_done(iid: str, p=Depends(person)):
    try:
        return maintenance.done(iid)
    except KeyError:
        raise HTTPException(status_code=404, detail="Aufgabe unbekannt")


@app.delete("/api/maintenance/{iid}")
def maintenance_delete(iid: str, p=Depends(can_edit)):
    try:
        maintenance.delete(iid)
        return {"ok": True}
    except KeyError:
        raise HTTPException(status_code=404, detail="Aufgabe unbekannt")


# ---------------------------------------------------------------- Pico-Firmware (OTA)
PICO_DIR = os.path.join(hub_config.DATA_DIR, "pico")    # z. B. pico/24v/manifest.json + Dateien


@app.get("/pico/{path:path}")
def pico_file(path: str, request: Request):
    """Firmware-Dateien für die Picos – nur im Heimnetz (über den Funnel kommt 127.0.0.1 → 404)."""
    from fastapi.responses import FileResponse
    host = request.client.host if request.client else ""
    if not (host.startswith("192.168.") or host.startswith("10.")):
        raise HTTPException(status_code=404)
    root = os.path.realpath(PICO_DIR)
    full = os.path.realpath(os.path.join(root, path))
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        raise HTTPException(status_code=404)
    return FileResponse(full, media_type="application/json" if full.endswith(".json") else "text/plain")


# ---------------------------------------------------------------- Türklingel (DoorBird)
import doorbird as _doorbird  # noqa: E402
from fastapi.responses import Response  # noqa: E402

doorbird = _doorbird.DoorBird(lambda: hub_config.get("doorbird") or {},
                              lambda host: hub_config.update({"doorbird": {"host": host}}), push, lan_ip)

# Türgong: beim Klingeln „Ding-Dong“ auf allen HomePods (doorbell_chime.py, braucht die Musik-Anbindung)
import doorbell_chime as _chime  # noqa: E402

chime = _chime.Chime(lambda: (hub_config.get("doorbird") or {}).get("chime") or {}, music)
doorbird.on_ring_start = chime.ring_async

# Gesichtserkennung: nur für den Text der Klingel-Push („Jo steht vor der Tür“) – öffnet nie die Tür (faces.py)
import faces as _faces  # noqa: E402

faces = _faces.Faces(lambda: (hub_config.get("doorbird") or {}).get("faces") or {},
                     lambda ch: hub_config.update({"doorbird": {"faces": ch}}),
                     lambda pid: next((x["name"] for x in people.list_people() if x["id"] == pid), None))
doorbird.faces = faces
faces.on_ready = lambda: doorbird.rescan_faces(only_missing=True)


class FaceImage(BaseModel):
    image: str                      # JPEG, Base64


@app.get("/api/faces")
def faces_state(p=Depends(person)):
    """Gesichtserkennung: Status, meine angelernten Bilder; der Besitzer sieht alle Personen."""
    st = faces.state()
    out = {k: st[k] for k in ("enabled", "ready", "status", "error")}
    out["mine"] = faces.samples_of(p["id"])
    out["doorbird"] = doorbird.configured
    if p["role"] == "owner":
        out["people"] = [{"name": x["name"], "app": bool(x["pid"]), "samples": len(x["samples"])} for x in faces.people()]
    return out


@app.put("/api/faces/settings")
def faces_settings(body: dict, p=Depends(owner)):
    faces.enable(bool(body.get("enabled")))
    return faces_state(p)


@app.post("/api/faces/me")
def faces_enroll_me(body: FaceImage, p=Depends(person)):
    """Eigenes Gesicht anlernen (Bild von der Frontkamera der App). Das Lernen passiert hier auf dem Hub."""
    import base64
    if not faces.enabled:
        raise HTTPException(status_code=409, detail="Gesichtserkennung ist ausgeschaltet – der Besitzer schaltet sie in der App ein")
    if not faces.ready:
        raise HTTPException(status_code=503, detail="Gesichtserkennung wird noch eingerichtet – bitte gleich nochmal")
    try:
        data = base64.b64decode(body.image, validate=False)
    except ValueError:
        raise HTTPException(status_code=400, detail="Bild nicht lesbar")
    if len(data) > 8_000_000:
        raise HTTPException(status_code=413, detail="Bild zu groß")
    try:
        sid = faces.enroll(p["name"], data, "app", pid=p["id"])
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    doorbird.rescan_faces()
    return {"id": sid, "mine": faces.samples_of(p["id"])}


@app.delete("/api/faces/me")
def faces_forget_me(p=Depends(person)):
    faces.remove(_faces._key(p["id"]))
    doorbird.rescan_faces()
    return {"mine": []}


@app.delete("/api/faces/me/{sid}")
def faces_forget_one(sid: str, p=Depends(person)):
    faces.remove(_faces._key(p["id"]), sid)
    doorbird.rescan_faces()
    return {"mine": faces.samples_of(p["id"])}


@app.get("/api/faces/thumb/{sid}")
def faces_thumb(sid: str, p=Depends(person)):
    """Vorschaubild eines angelernten Bildes – nur das eigene (der Besitzer darf alle)."""
    if p["role"] != "owner" and faces.owner_of_sample(sid) != _faces._key(p["id"]):
        raise HTTPException(status_code=404, detail="Bild nicht vorhanden")
    path = faces.thumb_path(sid)
    if not path:
        raise HTTPException(status_code=404, detail="Bild nicht vorhanden")
    with open(path, "rb") as f:
        return Response(f.read(), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


def _jpeg(data):
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/doorbird")
def doorbird_state(p=Depends(person)):
    return doorbird.state()


@app.get("/api/doorbird/snapshot/{rid}")
def doorbird_snapshot(rid: str, p=Depends(person)):
    """Bild vom Klingeln – lädt die App in die Mitteilung nach."""
    path = doorbird.image_path(rid)
    if not path:
        raise HTTPException(status_code=404, detail="Bild nicht (mehr) vorhanden")
    with open(path, "rb") as f:
        return _jpeg(f.read())


@app.get("/api/doorbird/live")
def doorbird_live(p=Depends(person)):
    img = doorbird.snapshot()
    if img is None:
        raise HTTPException(status_code=502, detail=doorbird.error or "DoorBird nicht erreichbar")
    return Response(img, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/doorbird/test")
def doorbird_test(p=Depends(person)):
    """Probe-Klingeln: Bild holen und Push nur an mich schicken."""
    if not doorbird.configured:
        raise HTTPException(status_code=400, detail="DoorBird ist nicht eingerichtet")
    return doorbird.ring(test=True, only=[p["id"]])


@app.post("/api/doorbird/chime/test")
def doorbird_chime_test(p=Depends(can_edit)):
    """Türgong probehalber auf den HomePods abspielen (auch wenn er ausgeschaltet ist)."""
    if not chime.available:
        raise HTTPException(status_code=503, detail=f"Musik nicht verfügbar: {_music_error}")
    return chime.ring(test=True) or {}



# ---------------------------------------------------------------- Wasser (JUDO-Enthärtung, i-safe Leckageschutz)
import judo as _judo  # noqa: E402

judo = _judo.Judo(lambda: hub_config.get("judo") or {}, push)


class WaterValve(BaseModel):
    open: bool


class WaterVacation(BaseModel):
    on: bool


def _judo_call(fn, *a):
    if not judo.configured:
        raise HTTPException(status_code=400, detail="Die Enthärtung ist nicht eingerichtet")
    try:
        return fn(*a)
    except _judo.JudoError as e:
        raise HTTPException(status_code=502, detail=f"JUDO: {e}")


@app.get("/api/water")
def water_state(p=Depends(person)):
    return judo.state()


@app.post("/api/water/valve")
def water_valve(body: WaterValve, p=Depends(can_edit)):
    """Wasser auf/zu (i-safe Leckageschutz). Gäste dürfen nicht."""
    print(f"[JUDO] Wasser {'AUF' if body.open else 'ZU'} durch {p.get('name')}", flush=True)
    return _judo_call(judo.set_valve, body.open)


@app.post("/api/water/vacation")
def water_vacation(body: WaterVacation, p=Depends(can_edit)):
    return _judo_call(judo.set_vacation, body.on)


def _water_prices():
    return (hub_config.get("judo") or {}).get("prices") or {}


class WaterPrices(BaseModel):
    water: float | None = None       # €/m³ Frischwasser
    sewage: float | None = None      # €/m³ Abwasser (Schmutzwasser)
    base_year: float | None = None   # €/Jahr Grundgebühren (Zähler, Abwasser-Grundgebühr …)


@app.get("/api/water/summary")
def water_summary(period: str = "day", date: str | None = None, p=Depends(person)):
    """Verbrauch je Stunde (Tag), je Tag (Monat) oder je Monat (Jahr). Kosten nur für Besitzer + Vollzugriff."""
    try:
        return judo.summary(period, date, _water_prices() if p["role"] in ("owner", "full") else None)
    except ValueError:
        raise HTTPException(status_code=400, detail="Ungültiges Datum")


@app.get("/api/water/prices")
def water_prices(p=Depends(can_edit)):
    return _water_prices()


@app.put("/api/water/prices")
def water_prices_set(body: WaterPrices, p=Depends(can_edit)):
    vals = body.model_dump()
    for k, v in vals.items():
        if v is not None and not (0 <= v <= 100000):
            raise HTTPException(status_code=400, detail="Preis außerhalb des Bereichs")
    hub_config.update({"judo": {"prices": vals}})
    return _water_prices()


@app.post("/api/water/regenerate")
def water_regenerate(p=Depends(can_edit)):
    return _judo_call(judo.regenerate)


class WaterSalt(BaseModel):
    kg: float


@app.post("/api/water/salt")
def water_salt(body: WaterSalt, p=Depends(can_edit)):
    """Salz nachgefüllt: neuen Salzvorrat in kg an die JUDO schreiben (ab Hub 2.64)."""
    print(f"[JUDO] Salz nachgefüllt ({body.kg} kg) durch {p.get('name')}", flush=True)
    return _judo_call(judo.set_salt, body.kg)


@app.post("/api/water/salt_error_ok")
def water_salt_error_ok(p=Depends(can_edit)):
    return judo.salt_error_ok()


@app.post("/api/water/lock_ok")
def water_lock_ok(p=Depends(can_edit)):
    """„Wasser läuft“: Verdacht auf Leckageschutz-Sperre verwerfen (ab Hub 2.55)."""
    print(f"[JUDO] Sperr-Verdacht verworfen durch {p.get('name')}", flush=True)
    return judo.lock_ok()


# ---------------------------------------------------------------- Aktion nötig (attention.py, ab Hub 2.55)
import attention as _attention  # noqa: E402


def _attention_gates(p):
    """Windalarm an und ein Tor der Wind-Automatik steht laut Schätzung noch offen (Schließen hat nicht geklappt)."""
    if not perms(p)["restricted"] or not wind_gate.s.get("alarm"):
        return []
    out = []
    gates = smart_gates.gates()
    for k in wind_gate.cfg().get("gates", []):
        g = gates.get(k)
        if not g:
            continue
        est = smart_gates.model(g).estimate()
        if est.get("known") and est.get("pos") is not None and est["pos"] > 0.01 and est.get("dir") != -1:
            out.append(_attention.item(
                f"gate.wind.{k}", "gate", "warning", "wind", f"{g['name']} offen bei Windalarm",
                "Die Wetterstation meldet Windalarm, das Tor steht aber noch offen.",
                open="gates", since=wind_gate.s.get("since")))
    return out


@app.get("/api/attention")
def attention_list(p=Depends(person)):
    """Alles, was gerade eine Aktion braucht – für die Banner oben auf der Startseite der App."""
    edit = p["role"] in ("owner", "full")
    providers = [
        lambda: _attention.water_items(judo.state(), edit, leak_hours=_judo.LEAK_HOURS),
        lambda: _attention.vacuum_items(vacuum.list()) if vacuum.configured else [],
        lambda: _attention.maintenance_items(maintenance.list()),
        lambda: _attention_gates(p),
    ]
    return _attention.collect(providers)


setup_web.attach(app, ctx={"luxor": luxor, "home": home, "daikin": daikin, "homeconnect": homeconnect, "push": push,
                           "vacuum": roborock, "kobold": kobold, "mower": mower, "miele": miele, "lg": lg, "updater": lambda: updater,
                           "nightheat": nightheat, "doorbird": doorbird, "faces": faces, "gate_pico": gate_pico, "gate_picos": gate_picos, "chime": chime, "music": music, "judo": judo,
                           "invite_link": invite_link, "local_url": local_url, "version": VERSION,
                           "reset_backend": lambda: _backend.update(key=None)})

