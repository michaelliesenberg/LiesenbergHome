"""Fußgänger-Modus fürs Tor: feste Abfolge von Tor-Impulsen mit Wartezeiten, ausgeführt auf dem Hub.

Das Tor hat keine Rückmeldung (kein Endschalter) – darum läuft alles nach Zeit, genau wie man es von Hand drücken würde.
Die Abfolge steht in gate-pedestrian.json und ist einstellbar (Besitzer), z. B.:

  {"devices": {"open": "lx:<Tor außen öffnen>", "step": "lx:<Start/Stop/Auf>"},
   "steps": [{"pulse": "open"}, {"wait": 15}, {"pulse": "step"}, {"wait": 3.5}, {"pulse": "step"}]}

Torstellung schätzen (ab 2.44.0, „smart“, Standard an):
  Jeder Tor-Impuls, der über den Hub geht (App, Szene, Ankommen, Fußgänger-Ablauf), läuft durch GateModel.
  Aus Befehl + Zeit (volle Fahrt „travel“ = 40 s) schätzt der Hub, wo das Tor steht. Damit plant der Fußgänger-
  Ablauf direkt: Tor zu → nur kurz auf; Tor ganz offen → gleich zufahren (statt auf/Stop/Zu, was bei offenem Tor
  das Zufahren sofort wieder stoppte); unbekannt (z. B. Handsender, den der Hub nicht sieht) → erst sicher ganz
  auf, dann zu, dann Spalt. Die eingestellte Abfolge liefert nur noch die Spaltzeit (Warten nach dem letzten „öffnen“).

Schutz:
  • Es läuft immer nur eine Abfolge; währenddessen lehnt der Hub andere Tor-Befehle ab (busy()).
  • Schlägt ein Impuls fehl, wird abgebrochen (keine weiteren Impulse) und eine Mitteilung geschickt.
  • Während Panik (LUXOR) startet nichts – Panik schaltet „Pedestrien“ mit ein (23.10.: Tor ging dadurch auf).
  • „Abbrechen“ beendet nur das Warten – es wird kein zusätzlicher Impuls gesendet (was ein Impuls bewirkt,
    hängt von der Torstellung ab; das soll der Mensch am Tor entscheiden).
"""
import json
import os
import re
import threading
import time

from hub_config import DATA_DIR

FILE = os.path.join(DATA_DIR, "gate-pedestrian.json")
MAX_WAIT = 120          # keine Wartezeit länger als 2 Minuten
MAX_STEPS = 12
POS_FILE = os.path.join(DATA_DIR, "gate-position.json")
TRAVEL = 40.0           # Sekunden für eine volle Fahrt (zu → ganz offen), Michael: „nach 40 s ist es offen“
MARGIN = 5.0            # Sicherheitszuschlag beim Zufahren
CLOSED_EPS = 0.05       # 2.66.8 (Michael 10.12.): Schätzung ≤ 5 % = zu (gestoppte Zufahrt ohne Endschalter steht auf 3 %)
STALE = 600.0           # so lange gilt die Schätzung nach dem letzten Hub-Impuls; danach „Tor vermutlich zu“
                        # (30.10.: über Nacht ohne Hub zugefahren – Selbstschließen/Handsender/Zentral aus)


def _default():
    return {"devices": {}, "steps": [{"pulse": "open"}, {"wait": 15}, {"pulse": "step"}, {"wait": 3.5}, {"pulse": "step"}],
            "confirmed": False}


def clean(cfg):
    """Nur erlaubte Felder, Zeiten begrenzen."""
    cfg = cfg if isinstance(cfg, dict) else {}
    devs = {k: str(v) for k, v in (cfg.get("devices") or {}).items() if k in ("open", "step", "close", "stop") and v}
    steps = []
    for s in (cfg.get("steps") or [])[:MAX_STEPS]:
        if isinstance(s, dict) and s.get("pulse") in ("open", "step", "close", "stop"):
            steps.append({"pulse": s["pulse"]})
        elif isinstance(s, dict) and isinstance(s.get("wait"), (int, float)):
            steps.append({"wait": round(max(0.2, min(MAX_WAIT, float(s["wait"]))), 1)})
    trig = str(cfg.get("trigger") or "") or None          # Gerät, dessen Einschalten den Ablauf startet (z. B. „Pedestrien“)
    travel = cfg.get("travel")
    travel = round(max(5.0, min(MAX_WAIT, float(travel))), 1) if isinstance(travel, (int, float)) else TRAVEL
    stale = cfg.get("stale")
    stale = round(max(30.0, min(86400.0, float(stale))), 0) if isinstance(stale, (int, float)) else STALE
    return {"devices": devs, "steps": steps, "confirmed": bool(cfg.get("confirmed")), "trigger": trig,
            "smart": cfg.get("smart") is not False, "travel": travel, "stale": stale}


def gap_seconds(steps):
    """Spaltzeit = Warten nach dem letzten „öffnen“, wenn danach noch ein Impuls (Stopp) kommt – sonst 3,5 s."""
    last = max((i for i, s in enumerate(steps) if s.get("pulse") == "open"), default=None)
    if last is not None and last + 2 < len(steps) and "wait" in steps[last + 1] and "pulse" in steps[last + 2]:
        return steps[last + 1]["wait"]
    return 3.5


class GateModel:
    """Geschätzte Torstellung ohne Endschalter – nur aus Impulsen und Zeit.

    pos: 0 = zu … 1 = ganz offen, None = unbekannt.  dir: +1 fährt auf, -1 fährt zu, 0 steht, None = unbekannt.
    last: zuletzt gefahrene Richtung (für Start/Stop-Impulse: nach Stopp fährt das Tor andersherum).
    Impuls-Logik des Antriebs: „öffnen“ fährt immer auf (bei ganz offen: nichts); „step“ (Start/Stop/Auf) stoppt eine
    Fahrt, aus dem Stand fährt es andersherum als zuletzt – aus ganz offen zu, aus zu auf."""

    def __init__(self, travel_fn=lambda: TRAVEL, path=POS_FILE, clock=time.time):
        self.travel_fn, self.path, self.clock = travel_fn, path, clock
        self._lock = threading.RLock()
        self.s = {"pos0": None, "dir": None, "since": clock(), "last": None, "by": None, "seen": None}
        # echte Rückmeldung (Tor-Pico, gate_pico.py): () → {"pos": 0/1/None, "dir": 1/-1/0} oder None (offline/unklar)
        self.feedback = None
        self.open_failed_at = None   # 2.66.7: Tor-Pico: „öffnen“ startete den Motor nicht (Tor stand offen)
        self.ped_at = None      # 2.66.7: Fußgänger-Ablauf gestartet (Hub-Uhr) – Tor-Pico lernt die Spaltfahrt als Zwischenstellung
        try:
            with open(path) as f:
                d = json.load(f)
            if isinstance(d, dict) and "dir" in d:
                self.s.update({k: d.get(k) for k in ("pos0", "dir", "since", "last", "by", "seen")})
        except (OSError, ValueError):
            pass

    def _save(self):
        try:
            with open(self.path + ".tmp", "w") as f:
                json.dump(self.s, f)
            os.replace(self.path + ".tmp", self.path)
        except OSError:
            pass

    def _settle(self, now):
        """Fahrt zu Ende gerechnet? → als stehend an der Endlage merken."""
        s, T = self.s, self.travel_fn()
        if s["dir"] in (1, -1) and self._fb_dir() == s["dir"]:
            return                                            # Tor-Pico: Motor läuft noch → nicht „angekommen“ rechnen
        if s["dir"] in (1, -1):
            el = max(0.0, now - (s["since"] or now))
            if s["pos0"] is None:
                if el >= T:                                   # volle Fahrtzeit vorbei → sicher in der Endlage
                    s.update(pos0=1.0 if s["dir"] > 0 else 0.0, last=s["dir"], dir=0, since=now)
            else:
                p = s["pos0"] + s["dir"] * el / T
                if (s["dir"] > 0 and p >= 1) or (s["dir"] < 0 and p <= 0):
                    s.update(pos0=1.0 if s["dir"] > 0 else 0.0, last=s["dir"], dir=0, since=now)

    def _fb_dir(self):
        try:
            fb = self.feedback() if self.feedback else None
        except Exception:
            fb = None
        return fb.get("dir") if fb else None

    def _pos(self, now):
        s = self.s
        if s["pos0"] is None:
            return None
        if s["dir"] in (1, -1):
            return max(0.0, min(1.0, s["pos0"] + s["dir"] * (now - s["since"]) / self.travel_fn()))
        return s["pos0"]

    def estimate(self, now=None):
        with self._lock:
            now = self.clock() if now is None else now
            self._settle(now)
            s, T = self.s, self.travel_fn()
            pos = self._pos(now)
            left = None                                       # Sekunden bis zur Endlage, falls in Fahrt
            if s["dir"] in (1, -1):
                el = now - s["since"]
                left = max(0.0, T - el) if pos is None else (1 - pos if s["dir"] > 0 else pos) * T
            known = pos is not None and s["dir"] is not None
            age = None if not s.get("seen") else round(max(0.0, now - s["seen"]), 1)   # seit letztem Hub-Impuls
            d, last, src = s["dir"], s["last"], "estimate"
            fb = None
            try:
                fb = self.feedback() if self.feedback else None
            except Exception:
                fb = None
            if fb and fb.get("dir") in (1, -1, 0):
                # Tor-Pico online: Richtung echt, Stellung an der Endlage echt; dazwischen aus der Schätzung
                src, age, d = "pico", 0.0, fb["dir"]
                if fb.get("pos") is not None:
                    pos = float(fb["pos"])
                    last = 1 if pos >= 1 else -1 if pos <= 0 else last
                if d in (1, -1):
                    last = d
                    if pos is not None:
                        if (d > 0 and pos >= 1) or (d < 0 and pos <= 0):     # Schätzung schon „angekommen“, Motor läuft noch
                            pos = 0.97 if d > 0 else 0.03
                        left = (1 - pos if d > 0 else pos) * T
                    else:
                        el = now - (s["since"] or now) if s["dir"] == d else 0.0
                        left = max(1.0, T - el)
                else:
                    left = None
                known = pos is not None
            return {"pos": None if pos is None else round(pos, 3), "dir": d, "last": last,
                    "left": None if left is None else round(left, 1), "known": known, "by": s["by"], "age": age,
                    "src": src}

    def sync(self, pos, d, by="Tor-Pico", now=None):
        """Echte Rückmeldung (Tor-Pico) übernehmen: pos 0.0/1.0 an der Endlage oder None (= aus der Schätzung
        weiterrechnen), d +1 fährt auf, -1 fährt zu, 0 steht. Läuft der Pico aus, rechnet die Schätzung von hier weiter."""
        with self._lock:
            now = self.clock() if now is None else now
            s = self.s
            if not (d in (1, -1) and s["dir"] == d):
                self._settle(now)
            cur = self._pos(now)
            if d in (1, -1) and s["dir"] == d and pos is None:
                s["by"], s["seen"] = by, now                 # fährt schon so (z. B. nach eigenem Hub-Impuls)
                self._save()
                return
            if s["dir"] in (1, -1):
                s["last"] = s["dir"]
            p = cur if pos is None else max(0.0, min(1.0, float(pos)))
            if d in (1, -1) and p is not None:
                p = min(p, 0.97) if d > 0 else max(p, 0.03)  # Motor läuft → noch nicht an der Endlage
            s.update(pos0=p, dir=d, since=now)
            if d in (1, -1):
                s["last"] = d
            elif pos is not None and pos >= 1:
                s["last"] = 1
            elif pos is not None and pos <= 0:
                s["last"] = -1
            s["by"], s["seen"] = by, now
            self._save()

    def observe(self, role, by="", now=None):
        """Ein Impuls ist rausgegangen (Rolle open/step/close/stop)."""
        with self._lock:
            now = self.clock() if now is None else now
            self._settle(now)
            s = self.s
            pos, d = self._pos(now), s["dir"]
            if role == "open":
                new = 0 if pos is not None and pos >= 1 and d == 0 else 1
            elif role == "close":
                new = 0 if pos is not None and pos <= 0 and d == 0 else -1
            elif role == "stop":
                new = 0
            elif role == "step":
                if d in (1, -1):
                    new = 0
                elif d == 0 and pos is not None and pos >= 1:
                    new = -1
                elif d == 0 and pos is not None and pos <= 0:
                    new = 1
                elif d == 0 and s["last"] in (1, -1):
                    new = -s["last"]
                else:
                    new = None                                # weiß nicht, was der Impuls bewirkt hat
            else:
                return
            if d in (1, -1):
                s["last"] = d
            if new is None:
                s.update(pos0=None, dir=None, since=now)
            else:
                if new in (1, -1) and d == new:
                    pos0, since = s["pos0"], s["since"]       # fährt schon so – nichts ändert sich
                else:
                    pos0, since = pos, now
                s.update(pos0=pos0, dir=new, since=since)
                if new in (1, -1):
                    s["last"] = new
            # 2.66.7: nie das alte „by“ behalten – sonst blieb nach einem Pico-Sync „Tor-Pico“ stehen, und der Tor-Pico
            # hielt den Stopp-Impuls des Fußgänger-Ablaufs für seinen eigenen (→ „gelernt: offen“ statt Zwischenstellung)
            s["by"] = by or "Hub"
            s["seen"] = now
            s["cmd_seen"] = now                               # 2.66.8: letzter echter Befehl (Pico-Syncs ändern ihn nicht)
            s["role"] = role                                  # 2.66.7: Tor-Pico prüft, ob „öffnen“ den Motor startete
            self._save()

    def mark_pedestrian(self, now=None):
        self.ped_at = self.clock() if now is None else now

    def forget(self):
        with self._lock:
            self.s.update(pos0=None, dir=None, since=self.clock(), last=None)
            self._save()


_MODELS, _MODELS_LOCK = {}, threading.Lock()


def model_for(open_id, travel_fn=lambda: TRAVEL):
    """Eine Schätzung je Tor (erkannt am „öffnen“-Ausgang) – Fußgänger-Ablauf und Tor Süd/Nord teilen sie sich."""
    with _MODELS_LOCK:
        m = _MODELS.get(open_id)
        if m is None:
            key = re.sub(r"[^A-Za-z0-9]", "", str(open_id))[-12:] or "tor"
            m = _MODELS[open_id] = GateModel(travel_fn, os.path.join(DATA_DIR, f"gate-position-{key}.json"))
        return m


def plan(est, travel, gap, stale=STALE):
    """Fußgänger-Abfolge aus der geschätzten Torstellung → (Schritte, Begründung).
    Ziel immer: Tor zu, dann „gap“ Sekunden auf, Stopp."""
    T, M = travel, MARGIN
    tail = [{"pulse": "open"}, {"wait": gap}, {"pulse": "step"}]
    pos, d, left = est["pos"], est["dir"], est["left"]

    def w(x):
        return {"wait": round(max(0.2, min(MAX_WAIT, x)), 1)}

    def close_from_open(extra=0.0):
        return [{"pulse": "step"}, w(T + M + extra)] + tail
    # lange kein Hub-Impuls → das Tor kann sich ohne den Hub bewegt haben; meist ist es dann zu.
    # Spalt öffnen: ist es doch offen, wirkt „öffnen“ nicht und der Stopp-Impuls fährt es ganz zu – nie offen stehen lassen.
    # 26.11. Michael: bekannte Stellung (auch per Wandtaster mitgelesen) gilt immer, nicht nur 10 min – sonst schloss
    # der Ablauf ein per Taster geöffnetes Tor ganz. Ist die Schätzung doch falsch (Handsender), endet jeder Plan mit
    # einem geschlossenen Tor.
    age = est.get("age")
    if d not in (1, -1) and not est["known"] and (age is None or age > stale):
        mins = "nie" if age is None else f"vor {age / 60:.0f} min"
        return list(tail), f"letzter Torbefehl über den Hub {mins} → Tor vermutlich zu, Spalt öffnen"
    # fährt gerade auf (auch bei unbekannter Stellung) und ist bald oben → abwarten, dann direkt zu
    if d == 1 and left is not None and (left <= 6 or not est["known"]):
        return [w(left + 1)] + close_from_open(), f"Tor fährt auf, in {left:.0f} s offen → abwarten, dann zu"
    if not est["known"]:
        # sicher: erst ganz auf (öffnen wirkt immer), dann zu, dann Spalt
        return [{"pulse": "open"}, w(T + 3)] + close_from_open(), "Torstellung unbekannt → erst ganz auf, dann zu"
    if d == 0 and pos <= 0.01:
        return list(tail), "Tor zu → direkt Spalt öffnen"
    if d == 0 and pos >= 0.99:
        return close_from_open(), "Tor ganz offen → direkt zufahren"
    if d == -1 and left is not None and left <= 6:
        return [w(left + 1)] + tail, f"Tor fährt zu, in {left:.0f} s zu → abwarten, dann Spalt"
    if d == 0 and est["last"] == 1:                           # steht nach Auffahrt → Start/Stop fährt zu
        return [{"pulse": "step"}, w(pos * T + M)] + tail, f"Tor steht bei {pos:.0%} → zufahren"
    # sonst (steht nach Zufahrt, fährt auf/zu): öffnen → Stopp → zu (wie der bisherige Ablauf)
    return ([{"pulse": "open"}, {"wait": 1.0}, {"pulse": "step"}, {"wait": 1.0}, {"pulse": "step"},
             w(min(1.0, pos + 3 / T) * T + M)] + tail, f"Tor bei {pos:.0%} → anhalten, zufahren")


OPEN_FAILED = "Tor-Pico: öffnen ohne Wirkung"     # gate_pico: „öffnen“ startete den Motor nicht → Tor stand offen


def open_failed(model, since):
    """Hat der Tor-Pico seit since gemeldet, dass „öffnen“ nichts bewirkt hat (Tor stand ganz offen)?"""
    at = getattr(model, "open_failed_at", None)
    return isinstance(at, (int, float)) and at >= since


def replan_open_failed(steps, i, gap, travel):
    """2.66.7 (Michael 10.12.): Schritt i ist der Stopp-Impuls nach „öffnen → Spalt“, aber das Tor stand ganz offen –
    der Impuls würde es zufahren und kein Spalt bliebe. Neu wie „von ganz offen“: zufahren, warten bis zu (höchstens
    Fahrzeit + 5 s), dann Spalt öffnen und stoppen."""
    new = [{"pulse": "step"}, {"wait_closed": round(travel + 5, 1)}, {"pulse": "open"}, {"wait": gap}, {"pulse": "step"}]
    return steps[:i] + new + steps[i + 1:]


def is_gap_stop(steps, i):
    """Ist Schritt i der Stopp-Impuls direkt nach „öffnen“ + Warten (der Spalt)?"""
    return i >= 2 and "pulse" in steps[i] and steps[i - 1].get("wait") is not None \
        and steps[i - 2].get("pulse") == "open"


def closed_now(model):
    try:
        e = model.estimate()
    except Exception:
        return False
    return e.get("dir") == 0 and e.get("pos") is not None and e["pos"] <= 0.01


class Pedestrian:
    def __init__(self, command_fn, notify_fn=None, sleep_fn=time.sleep, blocked_fn=None, model=None):
        self.command_fn, self.notify_fn, self.sleep_fn = command_fn, notify_fn, sleep_fn
        self._model = model
        self.blocked_fn = blocked_fn          # → Grund, warum gerade gar nichts starten darf (z. B. Panik), oder None
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self.state = {"running": False, "step": None, "last": None}
        self.pico_fn = None                   # → GatePico, der den Ablauf selbst fährt (Firmware ≥ 2.5.0), oder None

    def load(self):
        try:
            with open(FILE) as f:
                return clean(json.load(f))
        except (OSError, ValueError):
            return clean(_default())

    def save(self, cfg):
        old = self.load()
        for k in ("smart", "travel", "stale"):                 # ältere Apps kennen die Felder nicht → beim Speichern behalten
            if isinstance(cfg, dict) and k not in cfg:
                cfg[k] = old[k]
        cfg = clean(cfg)
        with open(FILE + ".tmp", "w") as f:
            json.dump(cfg, f, indent=1)
        os.replace(FILE + ".tmp", FILE)
        return cfg

    @property
    def model(self):
        return self._model or model_for(self.load()["devices"].get("open"), lambda: self.load()["travel"])

    def role_of(self, did, cfg=None):
        cfg = cfg or self.load()
        return next((r for r, d in cfg["devices"].items() if d == did), None)

    def observe_command(self, did, by=""):
        """Jeder Tor-Impuls über den Hub (App, Szene, Ankommen, eigener Ablauf) → Schätzung nachführen."""
        role = self.role_of(did)
        if role:
            self.model.observe(role, by)
            e = self.model.estimate()
            print(f"[TOR] Impuls {role} → geschätzt {_fmt(e)}", flush=True)

    def busy(self):
        return self._lock.locked()

    def problem(self, cfg=None):
        """Warum (noch) nicht startbar – oder None."""
        cfg = cfg or self.load()
        blocked = self.blocked_fn() if self.blocked_fn else None
        if blocked:
            return blocked
        if not cfg["confirmed"]:
            return "Fußgänger-Ablauf noch nicht bestätigt (Einstellungen → Tor)"
        if not cfg["steps"]:
            return "Kein Ablauf eingestellt"
        for s in cfg["steps"]:
            if "pulse" in s and not cfg["devices"].get(s["pulse"]):
                return f"Tor-Befehl „{s['pulse']}“ ist keinem Gerät zugeordnet"
        return None

    def start(self, who=""):
        cfg = self.load()
        err = self.problem(cfg)
        if err:
            raise ValueError(err)
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("Fußgänger-Ablauf läuft schon")
        self._cancel.clear()
        gp = None
        try:
            gp = self.pico_fn() if self.pico_fn else None
        except Exception as e:
            print(f"[TOR] Fußgänger über Pico: {e}", flush=True)
        try:
            self.model.mark_pedestrian()
        except Exception:
            pass
        if gp is not None:
            return self._start_pico(gp, cfg, who)
        why = "eingestellte Abfolge"
        if cfg["smart"]:
            est = self.model.estimate()
            steps, why = plan(est, cfg["travel"], gap_seconds(cfg["steps"]), cfg["stale"])
            cfg = {**cfg, "steps": steps}
            print(f"[TOR] Fußgänger: geschätzt {_fmt(est)} – {why}", flush=True)
        total = sum(s.get("wait", 0) for s in cfg["steps"])
        now = time.time()
        # Laufzustand für die App-Animation: Schritte, aktueller Schritt und seit wann (Hub-Uhrzeit)
        self.state = {"running": True, "run": int(now * 1000), "step": 0, "stepStarted": now, "by": who, "started": now,
                      "total": total, "steps": cfg["steps"], "why": why, "last": self.state.get("last")}
        threading.Thread(target=self._run, args=(cfg, who), daemon=True).start()
        return {"started": True, "seconds": total, "why": why}

    def cancel(self):
        self._cancel.set()

    # ---- Michael 5.12.: Tor Süd fährt den Ablauf selbst im Tor-Pico (kennt Motor und Stellung) – Hub leitet weiter
    def _start_pico(self, gp, cfg, who):
        gap = gap_seconds(cfg["steps"]) or 3.5
        prev = (gp.pedestrian_state() or {}).get("started")      # Ende eines früheren Laufs nicht als dieses werten
        try:
            gp.pedestrian(gap, who)
        except Exception as e:
            self._lock.release()
            raise RuntimeError(str(e))
        travel = gp.travel()
        closed = gp.live_pos is not None and gp.live_pos <= 0.01
        total = round(gap + (2 if closed else travel + 4), 1)
        now = time.time()
        self.state = {"running": True, "mode": "pico", "run": int(now * 1000), "step": 0, "stepStarted": now, "by": who,
                      "started": now, "total": total, "steps": [], "why": "Tor-Pico fährt den Ablauf",
                      "picoStep": None, "last": self.state.get("last")}
        threading.Thread(target=self._run_pico, args=(gp, who, gap, travel, prev), daemon=True).start()
        return {"started": True, "seconds": total, "why": "Tor-Pico"}

    def _run_pico(self, gp, who, gap, travel, prev=None):
        result, seen_running = "ok", False
        t0 = time.time()
        try:
            while True:
                if self._cancel.is_set():
                    gp.abort(who or "App")
                    result = "abgebrochen"
                    break
                ped = gp.pedestrian_state() or {}
                st = ped.get("state")
                self.state["picoStep"] = ped.get("step")
                if st == "running":
                    seen_running = True
                elif seen_running or (st in ("done", "aborted", "error") and ped.get("started") != prev
                                      and (ped.get("started") or 0) >= t0 - 5):
                    result = {"done": "ok", "aborted": "abgebrochen"}.get(st, f"Fehler: {ped.get('result') or st}")
                    break
                if not gp.online():
                    result = "Fehler: Tor-Pico nicht erreichbar"
                    break
                if time.time() - t0 > 2 * travel + gap + 30:
                    result = "Fehler: Tor-Pico meldet kein Ende"
                    break
                self.sleep_fn(0.25)
        finally:
            self.state.update({"running": False, "step": None, "picoStep": None,
                               "last": {"at": time.time(), "result": result, "by": who, "run": self.state.get("run")}})
            print(f"[TOR] Fußgänger über Tor-Pico ({who}): {result}", flush=True)
            if result == "ok":
                try:                                  # Schätzung: Spalt offen, steht
                    self.model.sync(min(0.5, gap / max(1.0, travel)), 0, "Tor-Pico Fußgänger")
                except Exception:
                    pass
            if result != "ok" and self.notify_fn:
                try:
                    self.notify_fn("Tor: Fußgänger-Ablauf " + ("abgebrochen" if result == "abgebrochen" else "fehlgeschlagen"),
                                   result + " – bitte am Tor nachsehen.")
                except Exception:
                    pass
            self._lock.release()

    # ---- Auslöser: Einschalten eines Geräts (Taster „Garage T4“ / Szene schaltet „Pedestrien“ an)
    def watch(self, read_fn, interval=0.5):
        """read_fn(device_id) → True/False/None. Startet den Ablauf bei „aus → an“ (nicht beim automatischen Ausgehen,
        nicht beim Hub-Start, wenn er schon an ist). Läuft schon ein Ablauf, wird das Einschalten ignoriert."""
        def loop():
            prev, prev_id = None, None
            while True:
                try:
                    trig = self.load().get("trigger")
                    if trig != prev_id:
                        prev, prev_id = None, trig
                    if trig:
                        on = read_fn(trig)
                        if on is True and prev is False:
                            self.sleep_fn(1)          # Panik schaltet „Pedestrien“ mit ein – Panik-Meldung abwarten
                            if self.busy():
                                print("[TOR] Fußgänger-Taster: Ablauf läuft schon – ignoriert", flush=True)
                            elif self.problem():
                                print(f"[TOR] Fußgänger-Taster: {self.problem()}", flush=True)
                            else:
                                self.start("Taster/Pedestrien")
                        if on is not None:
                            prev = on
                except Exception as e:
                    print(f"[TOR] Fußgänger-Taster: {e}", flush=True)
                    time.sleep(5)
                self.sleep_fn(interval)
        threading.Thread(target=loop, daemon=True).start()

    def _run(self, cfg, who):
        result = "ok"
        steps, i, opened_at, replanned = list(cfg["steps"]), 0, None, False
        try:
            while i < len(steps):
                s = steps[i]
                if not replanned and opened_at is not None and is_gap_stop(steps, i) \
                        and open_failed(self.model, opened_at):
                    replanned = True
                    steps = replan_open_failed(steps, i, steps[i - 1]["wait"], float(cfg.get("travel") or TRAVEL))
                    self.state["steps"] = steps
                    self.state["why"] = "Tor stand offen („öffnen“ ohne Wirkung) → zufahren, dann Spalt"
                    print("[TOR] Fußgänger: „öffnen“ ohne Wirkung, Tor stand offen → neu: zufahren, dann Spalt", flush=True)
                    s = steps[i]
                self.state["step"] = i
                self.state["stepStarted"] = time.time()
                if self._cancel.is_set():
                    result = "abgebrochen"
                    break
                if "pulse" in s:
                    did = cfg["devices"][s["pulse"]]
                    try:
                        self.command_fn(did, {"trigger": True})
                    except Exception as e:
                        result = f"Fehler bei Schritt {i + 1} ({s['pulse']}): {e}"
                        break
                    if s["pulse"] == "open":
                        opened_at = self.model.clock() - 0.5
                elif "wait_closed" in s:
                    t0 = time.time()
                    end = t0 + s["wait_closed"]
                    while time.time() < end and not self._cancel.is_set() \
                            and not (time.time() - t0 >= 3 and closed_now(self.model)):
                        self.sleep_fn(0.25)
                else:
                    end = time.time() + s["wait"]
                    while time.time() < end and not self._cancel.is_set():
                        self.sleep_fn(min(0.1, max(0.0, end - time.time())))
                i += 1
        finally:
            self.state.update({"running": False, "step": None,
                               "last": {"at": time.time(), "result": result, "by": who, "run": self.state.get("run")}})
            print(f"[TOR] Fußgänger ({who}): {result}", flush=True)
            if result.startswith("Fehler"):
                self.model.forget()               # Impuls fehlgeschlagen → ob er wirkte, weiß der Hub nicht
            if result != "ok" and self.notify_fn:
                try:
                    self.notify_fn("Tor: Fußgänger-Ablauf " + ("abgebrochen" if result == "abgebrochen" else "fehlgeschlagen"),
                                   result + " – bitte am Tor nachsehen.")
                except Exception:
                    pass
            self._lock.release()


def _fmt(e):
    if not e["known"]:
        return "unbekannt" + (" (fährt auf)" if e["dir"] == 1 else "")
    what = {1: "fährt auf", -1: "fährt zu", 0: "steht"}[e["dir"]]
    return f"{e['pos']:.0%} offen, {what}"
