"""Tor-Pico (W5500-LAN-Pico an der Torsteuerung) als echte Rückmeldung fürs Tor – NUR LESEN.

Befehle (öffnen / Start-Stop / Fußgänger) gehen weiter über KNX/LUXOR wie bisher. Der Hub fragt am Pico nur
GET <url>/status ab (etwa jede Sekunde) – nie /command/… oder /test/….

Pico-Firmware 2.0.x liefert (gate_control.status()):
  {"version": "2.0.3", "position": "open|closed|between|opening|closing|error_both_limits",
   "fully_open": bool, "fully_closed": bool, "motor": "opening"|"closing"|"both?"|null,
   "photocell_blocked": bool, "last_cmd": …, "raw": {"gp9": 0/1, …}, "pedestrian_busy": bool, …}

Daraus macht der Hub:
  position: open | closed | between | error | unknown      motion: opening | closing | stopped | unknown
  photocell: clear | blocked
und führt damit die Torstellung (gate_ped.GateModel) nach: an einer Endlage ist die Stellung exakt (auch nach langer
Zeit nicht „veraltet“, solange der Pico online ist), bei laufendem Motor ist die Richtung bekannt – auch wenn der
Handsender oder ein Taster das Tor bewegt hat. Fußgänger-Ablauf, „Tor zu“ und Windalarm planen dann mit der echten
Stellung. Ist der Pico offline oder unklar (z. B. beide Endlagen), gilt die bisherige Schätzung.

Einstellung in config.json (Standard aus – andere Installationen haben keinen Tor-Pico):
  "gate_pico": {"enabled": true, "url": "http://192.168.178.54", "gate": "sued", "use_for_gate": false,
                "push_photocell": false}
  enabled = nur abfragen und unter /api/gate/pico zeigen (Test). Erst use_for_gate = true lässt die Rückmeldung in die
  Torstellung (Fußgänger, Tor zu, Windalarm) einfließen – Michael 21.11.: erst testen, nichts ersetzen.

Seit Hub 2.66.0 (Michael 5.12.): ZWEI Tor-Picos (Süd = Quelle der Lichtschranke für beide Tore, Nord = Partner) –
config.json „gate_picos“: {"sued": {...}, "nord": {...}} (gleiche Felder wie oben; das alte „gate_pico“ gilt weiter für
sein Tor). Neu je Pico:
  * Mitteilung (Thema „gate“, zeitkritisch, an alle mit Tor-Recht), wenn der Pico „offline_push_s“ (20, seit 2.66.1) Sekunden nicht
    antwortet – auch direkt nach dem Hub-Start – oder wenn Nord meldet, dass von Süd nichts mehr kommt
    (photocell_source_ok = false, Firmware 2.4.0). Erinnerung alle „offline_repeat_h“ (6) Stunden, „wieder da“ bei Rückkehr.
  * Befehle über den Hub: POST <url>/command/open|close|stop. Stopp nur, wenn der Pico „Motor läuft“ meldet (ein Stopp
    ist dort ein Start-Impuls – im Stand würde er das Tor starten); der Pico prüft das selbst noch einmal.
    Bei unterbrochener Lichtschranke lehnt der Pico Zu mit HTTP 409 ab → Meldung in der App.
  * Ist Nord nicht eingestellt, übernimmt der Hub die Partner-Adresse, die Süd in /status meldet (photocell_detail.peer.ip).
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request

DEFAULT = {"enabled": False, "url": "", "gate": "sued", "interval": 1.0, "timeout": 2.0, "push_photocell": False,
           "use_for_gate": False, "pedestrian_pico": False, "travel": 40, "push_offline": True, "offline_push_s": 20, "offline_repeat_h": 6, "commands": True,
           "start_only": True}   # 6.12.: Auf/Zu-Ausgänge (开/关) kommen am Tor nicht an → App zeigt nur „Start“ (wie Handsender)
CMD_TIMEOUT = 4.0
CMDS = {"auf": "open", "open": "open", "zu": "close", "close": "close", "stopp": "stop", "stop": "stop",
        "start": "one", "one": "one"}
CMD_TEXT = {"open": "Auf", "close": "Zu", "stop": "Stopp", "one": "Start"}
FRESH = 5.0              # so lange gilt die letzte Antwort als aktuell
OFFLINE_AFTER = 3        # so viele Fehlversuche hintereinander → offline
BACKOFF = (1, 2, 5, 10, 30)
EVENTS = 30

TEXT = {"open": "Offen", "closed": "Geschlossen", "between": "Zwischenstellung", "error": "Rückmeldung unklar",
        "unknown": "Stellung unbekannt"}
MOTION_TEXT = {"opening": "Öffnet…", "closing": "Schließt…", "running": "Motor läuft…"}


def _base(url):
    u = (url or "").strip().rstrip("/")
    if u and not u.startswith("http"):
        u = "http://" + u
    return u


def _fetch(url, timeout):
    req = urllib.request.Request(_base(url) + "/status", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _post(url, cmd, timeout, token=None):
    """POST <url>/command/<cmd> → (HTTP-Status, JSON). HTTP-Fehler (z. B. 409 Lichtschranke) kommen als Status zurück."""
    h = {"Accept": "application/json", "Content-Length": "0"}
    if token:
        h["X-Auth-Token"] = token
    req = urllib.request.Request(_base(url) + "/command/" + cmd, data=b"", method="POST", headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8", "replace") or "{}")
        except ValueError:
            body = {}
        return e.code, body


def derive(st):
    """Pico-/status → {position, motion, photocell}."""
    st = st if isinstance(st, dict) else {}
    o, c = st.get("fully_open"), st.get("fully_closed")
    raw_pos = st.get("position")
    if o is None and c is None:                       # ältere Firmware ohne die Einzelfelder
        o, c = raw_pos == "open", raw_pos == "closed"
    if raw_pos == "error_both_limits" or (o and c):
        position = "error"
    elif o:
        position = "open"
    elif c:
        position = "closed"
    elif raw_pos in ("between", "opening", "closing", "stopped_between", "moving"):
        position = "between"
    else:
        position = "unknown"
    m = st.get("motor")
    if m is None and raw_pos in ("opening", "closing"):
        m = raw_pos
    motion = m if m in ("opening", "closing") else "stopped" if m is None else "unknown"
    mr = st.get("motor_running")                      # Firmware 2.4.0: Kondensatormotor, nur läuft ja/nein
    if mr is True and motion not in ("opening", "closing"):
        motion = raw_pos if raw_pos in ("opening", "closing") else "running"   # fw 2.5.0 kennt die Richtung
    elif mr is False:
        motion = "stopped"
    pb = st.get("photocell_blocked")
    photocell = None if pb is None else ("blocked" if pb else "clear")
    return {"position": position, "motion": motion, "photocell": photocell}


def feedback_of(d):
    """Abgeleiteter Zustand → Rückmeldung fürs GateModel {"pos": 0/1/None, "dir": 1/-1/0} oder None (unklar)."""
    if d["position"] == "error" or d["motion"] in ("unknown", "running"):
        return None
    if d["motion"] == "opening":
        return {"pos": None, "dir": 1}
    if d["motion"] == "closing":
        return {"pos": None, "dir": -1}
    if d["position"] == "open":
        return {"pos": 1.0, "dir": 0}
    if d["position"] == "closed":
        return {"pos": 0.0, "dir": 0}
    if d["position"] == "between":
        return {"pos": None, "dir": 0}
    return None


def text_of(d):
    if d["motion"] in MOTION_TEXT:
        return MOTION_TEXT[d["motion"]]
    return TEXT.get(d["position"], "unbekannt")


class GatePico:
    def __init__(self, cfg_fn, model_fn, push_fn=None, fetch=_fetch, clock=time.time, sleep_fn=time.sleep,
                 alert_fn=None, post=_post, key=None, name_fn=None, state_dir=None):
        """cfg_fn() → config.json „gate_pico“; model_fn(gate_key) → (GateModel, Tor-Name) oder (None, None).
        alert_fn(title, body) → Ausfall-Mitteilung; key = Tor (sued/nord), sonst aus der Einstellung."""
        self.cfg_fn, self.model_fn, self.push_fn = cfg_fn, model_fn, push_fn
        self.fetch, self.clock, self.sleep_fn = fetch, clock, sleep_fn
        self.alert_fn, self.post, self.key, self.name_fn = alert_fn, post, key, name_fn
        self.state_dir = state_dir
        self._down_since = self.clock()      # gilt ab Hub-Start: nie erreicht = auch ein Ausfall
        self._src_bad_since = None           # Nord: „von Süd kommt nichts“ seit
        self._alerted = {}                   # Art (offline/source) → letzte Mitteilung
        self.last_cmd = None
        self.last_stop = None                # {"time": Hub-Zeit, "reason"} – Pico-Uhr ist evtl. ohne NTP falsch
        self._prev_stop = None
        self._stop_init = False              # erster /status nach Hub-Start gesehen?
        # Stellung lernen (Michael 5.12.): ohne Endschalter am Pico gilt – läuft der Motor nach „Zu“, schließt das Tor;
        # hört er von selbst auf (kein Stopp-Impuls in der Fahrt), ist es zu. Genauso beim Öffnen.
        self.learned = self._load_learned()  # {"pos": open|closed|between|None, "dir": 1|-1|None, "at"}
        self._run_since = None               # Motor läuft seit
        self._run_dir = None                 # Richtung dieser Fahrt (+1 auf, -1 zu, None unbekannt)
        self._pending = None                 # (Richtung, Zeit) eigener Auf/Zu-Befehl
        self._stop_at = None                 # letzter gesehener Stopp-Impuls (Lichtschranke, Funk, App)
        # 2.66.7 (Michael 10.12.): Fußgänger-Lauf erkennen, egal auf welchem Weg (Hub-Plan, Pico-Ablauf, Taster)
        self._ped_at = None                  # Hub hat den Pico-Fußgänger gestartet
        self._ped_run = False                # diese Motorfahrt gehört zu einem Fußgänger-Ablauf
        self._run_base = None                # live_pos beim Motorstart
        self._last_run_start = None          # letzter Motorstart (Hub-Uhr)
        self._open_checked = None            # „öffnen“-Impuls (seen), der schon geprüft ist
        self._stop_live = False              # live_pos aus der eben gestoppten Fahrt gerechnet
        self._hold_between = False           # nach gestoppter Fahrt: Pico-„open“ ohne Endschalter nicht glauben
        self.live_pos = {"open": 1.0, "closed": 0.0}.get(self.learned.get("pos"))   # 0 zu … 1 offen (für die Animation)
        self._live_at = None
        self._lock = threading.RLock()
        self.status = None            # letzte Pico-Antwort (roh)
        self.derived = None
        self.last_ok = None
        self.fails = 0
        self.error = None
        self.last_change = None
        self.events = []
        self._model = None
        self._closing_at = None       # zuletzt „schließt“ gesehen (für die Lichtschranken-Mitteilung)

    def cfg(self):
        c = dict(DEFAULT)
        try:
            c.update(self.cfg_fn() or {})
        except Exception:
            pass
        return c

    def active(self):
        c = self.cfg()
        return bool(c.get("enabled") and c.get("url"))

    def online(self, now=None):
        now = self.clock() if now is None else now
        return bool(self.active() and self.last_ok and self.fails < OFFLINE_AFTER and now - self.last_ok <= FRESH)

    def feedback(self):
        """Für GateModel.estimate(): echte Stellung, solange der Pico online ist und eine klare Antwort hat.
        Bewusst OHNE self._lock: estimate() hält schon die GateModel-Sperre, poll_once() hält diese Sperre und ruft
        model.sync() – mit Sperre hier blockieren sich beide gegenseitig (Deadlock, Hub hängt)."""
        d = self.derived                                  # eine Referenz lesen ist atomar
        if not self.online() or not d:
            return None
        return feedback_of(d)

    # ---- Abfragen
    def _attach(self):
        """Rückmeldung an die Torstellung des eingestellten Tors hängen (Fußgänger-Ablauf und Tor Süd/Nord teilen sie)."""
        try:
            model, _ = self.model_fn(self.gate_key())
        except Exception:
            model = None
        if model is not self._model:
            if self._model is not None and getattr(self._model, "feedback", None) == self.feedback:
                self._model.feedback = None
            self._model = model
            if model is not None:
                model.feedback = self.feedback
        return model

    def poll_once(self):
        """Eine Abfrage. → True bei Erfolg."""
        c = self.cfg()
        if not self.active():
            if self._model is not None:
                self._model.feedback = None
                self._model = None
            return False
        if c.get("use_for_gate"):
            model = self._attach()
        else:
            model = None
            if self._model is not None:                  # nur Test: Torstellung bleibt wie ohne Pico
                if getattr(self._model, "feedback", None) == self.feedback:
                    self._model.feedback = None
                self._model = None
        try:
            st = self.fetch(c["url"], float(c.get("timeout") or 2.0))
            if not isinstance(st, dict):
                raise ValueError("keine JSON-Antwort")
        except Exception as e:
            with self._lock:
                was = self.online()
                self.fails += 1
                self.error = str(e)[:160]
                if was and not self.online():
                    self._event("offline", self.error)
                    print(f"[TOR-PICO] {self.gate_name()} offline: {self.error}", flush=True)
                if self._down_since is None:
                    self._down_since = self.last_ok or self.clock()
                self._src_bad_since = None
                self._check_alerts()
            return False
        now = self.clock()
        with self._lock:
            was_online = self.online(now)
            prev = self.derived
            d = derive(st)
            self._down_since = None
            ls = st.get("last_stop")
            first_status = not self._stop_init
            self._stop_init = True
            if isinstance(ls, dict) and ls != self._prev_stop:
                first = first_status
                # Erster Abruf nach Hub-Start: Pico-Zeit übernehmen; danach zählt die Hub-Uhr (Pico evtl. ohne NTP).
                t = now
                if first:
                    pt = ls.get("time")
                    t = pt if isinstance(pt, (int, float)) and abs(now - pt) < 86400 else None   # Pico-Uhr unplausibel
                self.last_stop = {"time": t, "reason": ls.get("reason")}
                if not first:
                    self._event("stop", f"Stopp: {ls.get('reason') or '?'}")
                    self._stop_at = now
                self._prev_stop = ls
            d = self._learn(d, now, st)
            self._update_live(d, st, now)
            self.status, self.derived, self.last_ok, self.fails, self.error = st, d, now, 0, None
            if st.get("photocell_source_ok") is False and (st.get("photocell_detail") or {}).get("role") == "peer":
                if self._src_bad_since is None:
                    self._src_bad_since = now
                    self._event("source", "Keine Lichtschranken-Meldung vom Partner-Pico")
            else:
                self._src_bad_since = None
            self._check_alerts()
            if not was_online:
                self._event("online", f"Firmware {st.get('version') or '?'}")
                print(f"[TOR-PICO] online, Firmware {st.get('version')}: {text_of(d)}", flush=True)
            if d["motion"] == "closing":
                self._closing_at = now
            changed = prev is None or (prev["position"], prev["motion"]) != (d["position"], d["motion"])
            if changed:
                self.last_change = now
                if prev is not None:
                    self._event("position", text_of(d))
                    print(f"[TOR-PICO] {text_of(d)}", flush=True)
                fb = feedback_of(d)
                if fb is not None and fb["pos"] is None and fb["dir"] == 0 and d["position"] == "between" \
                        and self._stop_live and self.live_pos is not None and 0 < self.live_pos < 1:
                    fb = {"pos": self.live_pos, "dir": 0}  # 2.66.7: gestoppt → Schätzung auf die Pico-Stellung
                if model is not None and fb is not None:
                    try:
                        model.sync(fb["pos"], fb["dir"], "Tor-Pico")
                    except Exception as e:
                        print(f"[TOR-PICO] Torstellung: {e}", flush=True)
            if prev is not None and prev.get("photocell") != d["photocell"] and d["photocell"]:
                self._event("photocell", "Lichtschranke unterbrochen" if d["photocell"] == "blocked" else "Lichtschranke frei")
                if d["photocell"] == "blocked":
                    closing = self._closing_at is not None and now - self._closing_at <= 3.0
                    print(f"[TOR-PICO] Lichtschranke unterbrochen{' beim Zufahren' if closing else ''}", flush=True)
                    if closing and c.get("push_photocell") and self.push_fn:
                        try:
                            self.push_fn("Tor: Lichtschranke unterbrochen",
                                         "Beim Zufahren war etwas in der Lichtschranke – das Tor hat angehalten.")
                        except Exception as e:
                            print(f"[TOR-PICO] Mitteilung: {e}", flush=True)
        return True

    # ---- Stellung lernen
    def _learn_path(self):
        if not self.state_dir:
            return None
        return os.path.join(self.state_dir, f"gate-pico-{self.gate_key()}.json")

    def _load_learned(self):
        try:
            with open(self._learn_path()) as f:
                d = json.load(f)
            if isinstance(d, dict):
                return {"pos": d.get("pos"), "dir": d.get("dir"), "at": d.get("at"), "by": d.get("by")}
        except (OSError, TypeError, ValueError):
            pass
        return {"pos": None, "dir": None, "at": None, "by": None}

    def _save_learned(self):
        p = self._learn_path()
        if not p:
            return
        try:
            with open(p + ".tmp", "w") as f:
                json.dump(self.learned, f)
            os.replace(p + ".tmp", p)
        except OSError:
            pass

    def _hub_dir(self, now):
        """Richtung aus einem Hub-Impuls über KNX (GateModel, letzte 5 s) – Auf über KNX fährt immer auf."""
        try:
            model, _ = self.model_fn(self.gate_key())
            s = model.s if model is not None else None
        except Exception:
            s = None
        if s and s.get("seen") and now - s["seen"] <= 5 and s.get("dir") in (1, -1) \
                and not str(s.get("by") or "").startswith("Tor-Pico"):
            return s["dir"]
        return None

    def _hub_stopped(self, since):
        """Hub-Impuls (KNX step/stop aus App, Fußgänger-Ablauf, Tor-Karte, Wind) während dieser Fahrt, der sie angehalten
        hat? GateModel steht dann auf dir 0 mit „seen“ nach dem Motorstart (2.66.5, Michael 9.12.: Fußgänger 3,5 s → war „offen“)."""
        try:
            model, _ = self.model_fn(self.gate_key())
            s = model.s if model is not None else None
        except Exception:
            s = None
        # 2.66.7: Impuls muss NACH dem gesehenen Motorstart kommen – ein Start/Stop-Impuls, der die Fahrt erst gestartet
        # hat (Tor stand, Hub dachte „fährt“), ist kein Stopp (Michael 10.12.: Tor offen, Hub dachte zu → „82 %“)
        return bool(s and s.get("seen") and s["seen"] > since and s.get("dir") == 0
                    and not str(s.get("by") or "").startswith("Tor-Pico"))

    def _ped_active(self, now):
        """Läuft gerade ein Fußgänger-Ablauf? Pico meldet ihn (fw ≥ 2.5.0), der Hub hat ihn eben gestartet, oder der
        Fußgänger-Ablauf/die Tor-Karte hat die Torstellung markiert (GateModel.ped_at)."""
        st = self.status or {}
        if st.get("pedestrian_busy") is True or (st.get("pedestrian") or {}).get("state") == "running":
            return True
        if self._ped_at is not None and now - self._ped_at <= 10:
            return True
        try:
            model, _ = self.model_fn(self.gate_key())
            at = getattr(model, "ped_at", None) if model is not None else None
        except Exception:
            at = None
        return isinstance(at, (int, float)) and 0 <= now - at <= 10

    def _check_open_pulse(self, now):
        """Hub hat „öffnen“ gesendet, der Motor läuft aber 2 s später immer noch nicht → das Tor steht ganz offen
        („öffnen“ wirkt nur dort nicht). Michael 10.12.: Tor war offen, Hub glaubte „zu“ – der Fußgänger-Stopp-Impuls fuhr
        es dann zu und der Hub las die Fahrt als Auffahrt. Jetzt: Stellung auf „offen“ korrigieren, bevor der nächste
        Impuls kommt (dann rechnet die Schätzung „Start/Stop aus offen → schließt“)."""
        try:
            model, _ = self.model_fn(self.gate_key())
            s = model.s if model is not None else None
        except Exception:
            model, s = None, None
        if not s or s.get("role") != "open" or s.get("dir") != 1 or not s.get("seen") \
                or str(s.get("by") or "").startswith("Tor-Pico"):
            return
        seen = s["seen"]
        if self._open_checked == seen or not (2.0 <= now - seen <= 10.0):
            return
        if self._last_run_start is not None and self._last_run_start >= seen - 0.5:
            return
        self._open_checked = seen
        self.learned = {"pos": "open", "dir": 1, "at": now, "by": "öffnen ohne Wirkung"}
        self._save_learned()
        self.live_pos = 1.0
        self._event("learn", "„Öffnen“ ohne Motorlauf → Tor ist offen")
        print(f"[TOR-PICO] {self.gate_name()}: „öffnen“ ohne Motorlauf → Tor steht offen (Schätzung korrigiert)", flush=True)
        try:
            model.open_failed_at = now
            model.sync(1.0, 0, "Tor-Pico: öffnen ohne Wirkung")
        except Exception as e:
            print(f"[TOR-PICO] Torstellung: {e}", flush=True)

    def _learn(self, d, now, st=None):
        """Motor-Flanken → gelernte Stellung; ergänzt d (position/motion), solange der Pico keine Endlagen hat."""
        running = d["motion"] in ("opening", "closing", "running")
        L = self.learned
        if st is not None:
            self.status = st                                # für _ped_active (Pico-Fußgängerzustand dieser Antwort)
        if not running and self._run_since is None:
            self._check_open_pulse(now)
        if running and self._run_since is None:            # Motor startet
            self._run_since = now
            self._last_run_start = now
            self._stop_live = False
            self._ped_run = False
            self._hold_between = False
            self._run_base = self.live_pos
            if d["motion"] in ("opening", "closing"):
                self._run_dir = 1 if d["motion"] == "opening" else -1
            elif self._pending and now - self._pending[1] <= 5:
                self._run_dir = self._pending[0]
            elif self._hub_dir(now) is not None:
                self._run_dir = self._hub_dir(now)
            elif L["pos"] == "open":                        # Start aus dem Stand: andersherum als zuletzt
                self._run_dir = -1
            elif L["pos"] == "closed":
                self._run_dir = 1
            elif L["dir"] in (1, -1):
                self._run_dir = -L["dir"]
            else:
                self._run_dir = None
            self._pending = None
            if self._ped_active(now):
                self._ped_run = True
            self._event("run", "Motor läuft: " + {1: "öffnet", -1: "schließt"}.get(self._run_dir, "Richtung unbekannt"))
        elif running and self._ped_active(now):
            self._ped_run = True
        if not running and self._run_since is not None:    # Motor steht wieder
            ran = now - self._run_since
            stopped = (self._stop_at is not None and self._stop_at >= self._run_since - 0.5) \
                or self._hub_stopped(self._run_since)
            # Fußgänger endet immer mit „auf → Spalt → Stopp“: eine kurze Auffahrt darin ist nie „ganz offen“
            ped = self._ped_run and self._run_dir != -1 and ran < 0.9 * self.travel()
            stopped = stopped or ped
            if stopped:
                pos = "between"
            elif self._run_dir == 1:
                pos = "open"
            elif self._run_dir == -1:
                pos = "closed"
            else:
                pos = None
            self.learned = {"pos": pos, "dir": self._run_dir, "at": now, "by": "stopp" if stopped else "endlage",
                            "ran": round(ran, 1)}
            self._save_learned()
            self._event("learn", {"open": "Gelernt: offen", "closed": "Gelernt: zu",
                                  "between": "Gelernt: Zwischenstellung (gestoppt)"}.get(pos, "Stellung unbekannt"))
            self._stop_live = stopped
            if stopped and self._run_dir in (1, None):     # Spalt: Stellung = Laufzeit / Fahrzeit ab Startstellung
                base = self._run_base if self._run_base is not None and self._run_base < 0.97 else 0.0
                self.live_pos = max(0.03, min(0.97, base + ran / self.travel()))
            elif stopped and self._run_dir == -1 and self._run_base is not None:
                self.live_pos = max(0.03, min(0.97, self._run_base - ran / self.travel()))
            self._hold_between = stopped
            print(f"[TOR-PICO] {self.gate_name()}: Motor aus nach {ran:.0f} s → {pos or 'unbekannt'}"
                  f"{' (Fußgänger)' if self._ped_run else ''}", flush=True)
            self._run_since, self._run_dir, self._ped_run = None, None, False
        d = dict(d)
        if not running and self._hold_between and d["position"] == "open" \
                and (self.status or {}).get("fully_open") is not True:
            d["position"] = "between"                      # Pico rät „offen“ nach gestoppter Fahrt – ohne Endschalter nicht
            d["learned"] = True
        if d["position"] == "unknown":                     # Pico hat keine Endlagen → gelernte Stellung zeigen
            if running:
                d["position"] = "between"
            elif self.learned.get("pos") in ("open", "closed", "between"):
                d["position"] = self.learned["pos"]
            d["learned"] = True
        if running and d["motion"] == "running" and self._run_dir in (1, -1):
            d["motion"] = "opening" if self._run_dir == 1 else "closing"
        return d

    # ---- 2.66.8 (Michael 10.12.): Windschutz prüft seine Fahrt selbst über den Pico (Motor läuft ja/nein)
    def motor_now(self):
        """Pico frisch lesen → True/False (Motor läuft), None = nicht erreichbar/keine Angabe."""
        if not self.active():
            return None
        try:
            st = self.fetch(self.cfg()["url"], 2.0)
        except Exception:
            return None
        r = st.get("motor_running") if isinstance(st, dict) else None
        return r if isinstance(r, bool) else None

    def ran_since(self, t):
        """Ist der Motor nach Hub-Zeit t angelaufen (auch per Handsender/Funk, den der Hub sonst nicht sieht)?"""
        return self._last_run_start is not None and self._last_run_start > t

    def set_closed(self, by):
        """Geprüft zu (Windschutz: Zufahrt endete von selbst) → gelernte Stellung zu, Richtung abwärts."""
        with self._lock:
            now = self.clock()
            self.learned = {"pos": "closed", "dir": -1, "at": now, "by": by}
            self._save_learned()
            self.live_pos = 0.0
            self._hold_between = False
            self._stop_live = False
            self._event("learn", f"Gelernt: zu ({by})")

    def travel(self, st=None):
        st = st if st is not None else (self.status or {})
        try:
            t = st.get("travel_s")
            if isinstance(t, dict):                    # Pico 2.5.0: {"opening": s, "closing": s}
                t = max([float(v) for v in t.values() if isinstance(v, (int, float)) and v > 0] or [0])
            return max(5.0, float(t or self.cfg().get("travel") or 40))
        except (TypeError, ValueError):
            return 40.0

    def _update_live(self, d, st, now):
        """Stellung 0…1 fürs Tor-Bild: Endlage exakt, in der Fahrt aus Fahrzeit hochgerechnet, gestoppt = bleibt."""
        dt = 0.0 if self._live_at is None else max(0.0, min(5.0, now - self._live_at))
        self._live_at = now
        if d["position"] == "open" and d["motion"] == "stopped":
            self.live_pos = 1.0
        elif d["position"] == "closed" and d["motion"] == "stopped":
            self.live_pos = 0.0
        elif d["motion"] in ("opening", "closing"):
            sign = 1 if d["motion"] == "opening" else -1
            base = self.live_pos if self.live_pos is not None else (0.0 if sign > 0 else 1.0)
            self.live_pos = max(0.03, min(0.97, base + sign * dt / self.travel(st)))

    # ---- Fußgänger im Pico (Firmware ≥ 2.5.0, nur Tor Süd): Hub leitet nur weiter
    def pedestrian_ready(self):
        c = self.cfg()
        return bool(self.active() and c.get("pedestrian_pico") and self.online()
                    and isinstance((self.status or {}).get("pedestrian"), dict))

    def pedestrian_state(self):
        p = (self.status or {}).get("pedestrian")
        return p if isinstance(p, dict) else None

    def pedestrian(self, gap_s, who=""):
        c = self.cfg()
        if not self.pedestrian_ready():
            raise RuntimeError("Fußgänger über den Tor-Pico geht gerade nicht")
        code, body = self.post(c["url"], f"pedestrian?gap_ms={int(round(gap_s * 1000))}", CMD_TIMEOUT, c.get("token"))
        body = body if isinstance(body, dict) else {}
        if code not in (200, 202) or body.get("ok") is False:
            msg = body.get("error") or f"HTTP {code}"
            self._event("cmd", f"Fußgänger ({who}): {msg}")
            raise RuntimeError(f"{self.gate_name()}: Fußgänger abgelehnt ({msg})")
        self._event("cmd", f"Fußgänger ({who})")
        self._ped_at = self.clock()
        print(f"[TOR-PICO] {self.gate_name()}: Fußgänger von {who} → {body}", flush=True)
        return body

    def abort(self, who=""):
        """Laufenden Pico-Ablauf abbrechen: /command/stop (Impuls gibt der Pico nur, wenn der Motor läuft)."""
        c = self.cfg()
        try:
            code, body = self.post(c["url"], "stop", CMD_TIMEOUT, c.get("token"))
            self._stop_at = self.clock()
            self._event("cmd", f"Abbruch ({who})")
            return code == 200
        except Exception as e:
            print(f"[TOR-PICO] Abbruch: {e}", flush=True)
            return False

    def gate_key(self):
        return self.key or self.cfg().get("gate") or "sued"

    def gate_name(self):
        n = None
        if self.name_fn:
            try:
                n = self.name_fn(self.gate_key())
            except Exception:
                n = None
        return n or {"sued": "Tor Süd", "nord": "Tor Nord"}.get(self.gate_key(), "Tor")

    def is_source(self):
        """Hängt an diesem Pico die Lichtschranke (für beide Tore)? Aus der letzten Antwort, sonst Tor Süd."""
        role = ((self.status or {}).get("photocell_detail") or {}).get("role")
        if role in ("source", "peer"):
            return role == "source"
        return self.gate_key() == "sued"

    def _alert(self, kind, title, body, now):
        self._alerted[kind] = now
        print(f"[TOR-PICO] Mitteilung: {title} – {body}", flush=True)
        if self.alert_fn:
            try:
                self.alert_fn(title, body)
            except Exception as e:
                print(f"[TOR-PICO] Mitteilung: {e}", flush=True)

    def _check_alerts(self, now=None):
        """Ausfall-Mitteilungen: Pico antwortet nicht / Partner meldet keine Lichtschranke. Einmal, dann Erinnerung."""
        c = self.cfg()
        if not self.active() or not c.get("push_offline", True):
            return
        now = self.clock() if now is None else now
        after = float(c.get("offline_push_s") or 20)
        rep = float(c.get("offline_repeat_h") or 0) * 3600
        name = self.gate_name()
        ip = _base(c.get("url")).replace("http://", "")
        conds = {"offline": self._down_since, "source": self._src_bad_since}
        for kind, since in conds.items():
            last = self._alerted.get(kind)
            if since is not None and now - since >= after:
                if last is None or (rep and now - last >= rep):
                    mins = max(1, int(round((now - since) / 60)))
                    dur = f"{mins} Min." if mins < 120 else f"{mins // 60} Std."
                    if kind == "offline":
                        title = f"{name}: Tor-Pico offline"
                        body = f"Der Pico am {name} ({ip}) antwortet seit {dur} nicht."
                        if self.is_source():
                            body += " Er überwacht die Lichtschranke für BEIDE Tore – bis er wieder läuft, stoppt kein Tor bei Unterbrechung. Tore nur auf Sicht bedienen."
                    else:
                        title = f"{name}: keine Lichtschranke"
                        body = (f"{name} bekommt seit {dur} keine Lichtschranken-Meldung vom anderen Tor-Pico "
                                "(Tor Süd ausgefallen?). Tor nur auf Sicht bedienen.")
                    if last is not None:
                        title += " (Erinnerung)"
                    self._alert(kind, title, body, now)
            elif since is None and last is not None:
                del self._alerted[kind]
                self._alert(kind + "_ok", f"{name}: wieder da" if kind == "offline" else f"{name}: Lichtschranke wieder da",
                            "Tor-Pico antwortet wieder." if kind == "offline" else "Die Lichtschranken-Meldung kommt wieder an.", now)
                self._alerted.pop(kind + "_ok", None)

    # ---- Befehle (Michael 5.12.: Auf / Zu / Stopp aus der App über den Pico)
    def command(self, cmd, who=""):
        """cmd auf|zu|stopp (oder open|close|stop) → {"ok", "sent", "text"}. ValueError = unbekannter Befehl,
        RuntimeError = geht gerade nicht (Text für die App)."""
        c = self.cfg()
        pc = CMDS.get((cmd or "").lower())
        if pc is None:
            raise ValueError("Befehl muss auf, zu, stopp oder start sein")
        if not self.active():
            raise RuntimeError("Tor-Pico ist am Hub nicht eingerichtet")
        if not c.get("commands", True):
            raise RuntimeError("Befehle über den Tor-Pico sind am Hub ausgeschaltet")
        name = self.gate_name()
        if not self.online():
            raise RuntimeError(f"Tor-Pico {name} ist nicht erreichbar")
        if pc == "stop":
            # Stopp ist am Tor ein Start-Impuls – im Stand würde er das Tor starten. Nur senden, wenn der Pico gerade
            # „Motor läuft“ meldet (der Pico prüft das vor dem Impuls noch einmal selbst).
            st = self.status or {}
            try:                                      # frisch lesen – der letzte Abruf kann 1 s alt sein
                fresh = self.fetch(c["url"], float(c.get("timeout") or 2.0))
                if isinstance(fresh, dict):
                    st = fresh
            except Exception:
                pass
            running = st.get("motor_running")
            if running is None:
                running = (self.derived or {}).get("motion") in ("opening", "closing", "running")
            if not running:
                self._event("cmd", f"Stopp ({who}): Tor steht – nichts gesendet")
                return {"ok": True, "sent": False, "text": f"{name} steht – Stopp nicht nötig"}
        prev_check = (self.status or {}).get("start_check")
        try:
            code, body = self.post(c["url"], pc, CMD_TIMEOUT, c.get("token"))
        except Exception as e:
            self._event("cmd", f"{CMD_TEXT[pc]} ({who}): Fehler {str(e)[:80]}")
            raise RuntimeError(f"Tor-Pico {name} nicht erreichbar: {str(e)[:80]}")
        body = body if isinstance(body, dict) else {}
        self.last_cmd = {"at": self.clock(), "cmd": pc, "by": who, "code": code}
        if code == 409:
            msg = body.get("error") or "abgelehnt"
            self._event("cmd", f"{CMD_TEXT[pc]} ({who}): {msg}")
            raise RuntimeError(f"{name}: {msg} – {CMD_TEXT[pc]} nicht ausgeführt")
        if code != 200 or body.get("ok") is False:
            msg = body.get("error") or body.get("info") or f"HTTP {code}"
            self._event("cmd", f"{CMD_TEXT[pc]} ({who}): {msg}")
            raise RuntimeError(f"{name}: {CMD_TEXT[pc]} fehlgeschlagen ({msg})")
        sent = body.get("sent", True) is not False
        if sent and pc in ("open", "close"):
            self._pending = (1 if pc == "open" else -1, self.clock())
            if self._run_since is not None:                # fährt schon: neue Richtung gilt ab jetzt
                self._run_dir = self._pending[0]
        elif sent and pc == "stop":
            self._stop_at = self.clock()
        elif sent and pc == "one" and self._run_since is not None:
            self._stop_at = self.clock()              # Start während der Fahrt = Stopp (Handsender-Logik)
        self._event("cmd", f"{CMD_TEXT[pc]} ({who}){'' if sent else ' – Motor lief nicht, nichts gesendet'}")
        print(f"[TOR-PICO] {name}: {CMD_TEXT[pc]} von {who} → {body}", flush=True)
        if sent and pc in ("open", "close"):
            model = self._model_for_cmd()
            if model is not None:
                try:
                    model.sync(None, 1 if pc == "open" else -1, f"Tor-Pico {CMD_TEXT[pc]}")
                except Exception as e:
                    print(f"[TOR-PICO] Torstellung: {e}", flush=True)
        started, retried = body.get("started"), body.get("retried")
        if sent and pc in ("open", "close") and body.get("start_check") == "pending":
            # fw ≥ 2.6.1: Pico prüft im Hintergrund, ob der Motor anläuft (wiederholt den Impuls sonst 1×) – Ergebnis in
            # /status start_check {cmd, started, retried, time}. Bis ~7 s nachlesen, bis ein neues Ergebnis da ist.
            end = self.clock() + 7.0
            while self.clock() < end:
                self.sleep_fn(0.5)
                try:
                    st2 = self.fetch(c["url"], 2.0)
                except Exception:
                    continue
                sc = (st2 or {}).get("start_check")
                if isinstance(sc, dict) and sc != prev_check and sc.get("started") is not None:
                    started, retried = sc.get("started"), sc.get("retried")
                    break
        body = {**body, "retried": retried}
        if sent and pc in ("open", "close") and started is False:
            self._event("cmd", f"{CMD_TEXT[pc]}: Tor hat nicht reagiert")
            return {"ok": True, "sent": True, "started": False, "retried": body.get("retried"),
                    "text": f"{name}: Tor hat auf „{CMD_TEXT[pc]}“ nicht reagiert – bitte am Tor nachsehen"}
        if sent:
            text = f"{name}: {CMD_TEXT[pc]} gesendet" + (" (2. Impuls nötig)" if body.get("retried") else "")
        else:
            text = f"{name} stand schon – Stopp nicht nötig"
        return {"ok": True, "sent": sent, "started": started, "retried": body.get("retried"), "text": text}

    def _model_for_cmd(self):
        try:
            model, _ = self.model_fn(self.gate_key())
            return model
        except Exception:
            return None

    def _event(self, kind, text):
        self.events.append({"at": self.clock(), "kind": kind, "text": text})
        del self.events[:-EVENTS]

    def loop(self):
        def run():
            while True:
                ok = False
                try:
                    ok = self.poll_once()
                except Exception as e:
                    print(f"[TOR-PICO] {e}", flush=True)
                c = self.cfg()
                if not self.active():
                    wait = 10.0
                elif ok or self.fails == 0:
                    wait = max(0.5, float(c.get("interval") or 1.0))
                else:
                    wait = float(BACKOFF[min(len(BACKOFF) - 1, max(0, self.fails - 1))])
                self.sleep_fn(wait)
        threading.Thread(target=run, daemon=True, name="gate-pico").start()

    # ---- für die App
    def info(self, estimate=None, gate_name=None, devices=None):
        with self._lock:
            c = self.cfg()
            if not self.active():
                return {"enabled": False}
            on = self.online()
            d = self.derived or {"position": "unknown", "motion": "unknown", "photocell": None}
            st = self.status or {}
            out = {"enabled": True, "online": on, "gate": self.gate_key(), "gateName": gate_name or self.gate_name(),
                   "devices": devices or [], "commands": bool(c.get("commands", True)),
                   "buttons": ["start"] if c.get("start_only", True) else ["auf", "zu", "stopp"], "source": self.is_source(),
                   "offlineSince": self._down_since if not on else None,
                   "sourceOk": (self.status or {}).get("photocell_source_ok") if on else None,
                   "lastStop": self.last_stop,
                   "url": c.get("url"), "error": self.error, "lastOk": self.last_ok, "lastChange": self.last_change,
                   "now": self.clock(), "events": list(self.events[-10:]), "estimate": estimate,
                   "pushPhotocell": bool(c.get("push_photocell")), "useForGate": bool(c.get("use_for_gate"))}
            if on:
                out.update({"position": d["position"], "motion": d["motion"], "photocell": d["photocell"],
                            "text": text_of(d), "version": st.get("version"), "raw": st.get("raw"),
                            "fullyOpen": st.get("fully_open"), "fullyClosed": st.get("fully_closed"),
                            "motor": st.get("motor"), "picoPosition": st.get("position"),
                            "motorRunning": st.get("motor_running"), "photocellState": st.get("photocell"),
                            "learned": bool(d.get("learned")), "learnedAt": self.learned.get("at"),
                            "livePos": None if self.live_pos is None else round(self.live_pos, 3),
                            "travel": self.travel(), "pedestrianPico": self.pedestrian_ready(),
                            "pedestrian": self.pedestrian_state(),
                            "pedestrianBusy": st.get("pedestrian_busy"), "lastCmd": st.get("last_cmd")})
            else:
                out.update({"position": "unknown", "motion": "unknown", "photocell": None, "text": "Tor-Pico offline",
                            "version": st.get("version")})
            return out
