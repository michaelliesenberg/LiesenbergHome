"""Windalarm → Tor zu (Michael 17.11.).

Die KNX-Wetterstation meldet Windalarm (IP1-Datenpunkte 2 „Windalarm 1“ und 3 „Windalarm 2“, Gruppenadressen 10953/10954,
dieselben, auf die die Jalousien und Markisen mit „Teilnahme Windalarm“ hochfahren). Sobald einer davon angeht:

  1. Mitteilung an alle (Abo wx_gust „Sturmböen“): starker Wind, Tor wird geschlossen.
  2. Tor zu – Michaels schnellster Weg, egal ob Fußgänger-Spalt, halb offen oder in Fahrt:
       „öffnen“ → 1,5 s → Start/Stop (hält an) → 2 s → Start/Stop (fährt zu, weil zuletzt aufwärts) – dann stehen lassen.
     Nur wenn die Schätzung sagt „steht ganz offen“, reicht ein Start/Stop (dort wirkt „öffnen“ nicht, Michaels Folge
     würde das Tor nur kurz zu- und wieder anhalten lassen).
  3. Merken: hat der Wind das Tor geschlossen und seitdem hat niemand das Tor über Hub oder Wandtaster bewegt,
     beim nächsten Windalarm nicht noch einmal (Handsender sieht der Hub nicht).

2.66.8 (Michael 10.12.): Tor Süd ging beim zweiten Windalarm AUF. Ablauf: 11:50 „öffnen, anhalten, zufahren“ hat das
  fast geschlossene Tor (gestoppte Zufahrt = Schätzung 3 %) richtig zugefahren, der Hub las die Fahrt aber als „öffnet“
  (Pico fw 2.6.2 meldet keine Richtung) → „offen“; die Sperre „schon geschlossen“ hob jede Pico-Meldung auf; 12:01 fuhr
  ein Start/Stop das geschlossene Tor ganz auf. Jetzt:
  - Schätzung ≤ 5 % (gate_ped.CLOSED_EPS) oder letzte Zufahrt (Pico) ≥ 90 % der Fahrzeit und von selbst geendet = zu.
  - Sperre nach dem Wind-Schließen gilt, bis ein echter Befehl (Hub/Taster, GateModel cmd_seen) kommt oder der Pico
    einen Motorlauf sieht (auch Handsender) – Pico-Stellungsmeldungen allein heben sie nicht mehr auf.
  - Mit Tor-Pico: „öffnen“ als Probe – läuft der Motor nicht an, steht das Tor ganz offen → ein Start/Stop fährt zu;
    läuft er an → anhalten, zufahren. Danach Endprüfung: Motor läuft an und hält von selbst an → zu (Hub merkt sich
    „zu“), sonst Mitteilung „evtl. offen“. Ohne Pico wie bisher.
  - Mitteilung (Thema Tor) nach jeder Windschutz-Fahrt mit Endstellung.

Nach dem Windalarm geht das Tor nicht wieder auf. Einstellung in config.json → "wind_gate":
  {"enabled": true, "gates": ["sued"]}     # sued = Tor Süd (Michael 17.11.: nur Süd); seit 20.11. Süd = außen, Nord = innen

Auslöser (Michael 24.11.): „Windalarm 2“ der Wetterstation hat eine sehr niedrige Schwelle (war bei 0–10 kn dauernd an),
LUXORliving zeigt ihn nicht → Tor ging „von selbst“ zu. Deshalb misst der Hub jetzt selbst (source "speed", Standard):
  Windstärke (IP1-Dp 1, Knoten) alle 5 s; Windalarm, wenn der DURCHSCHNITT der letzten "seconds" Sekunden ≥ "kmh" ist –
  eine einzelne Böe reicht nicht. Vorbei, wenn der Durchschnitt "clear_min" Minuten lang unter der Schwelle bleibt.
  {"source": "speed", "kmh": 50, "seconds": 60, "clear_min": 10}     # 2.66.8 (Michael 10.12.): 50 statt 40 km/h
  source "knx" = wie 2.54: KNX-Windalarm 1/2 (Dp 2/3) der Wetterstation.
Zustand in DATA_DIR/wind-gate.json.
"""
import json
import os
import threading
import time

from hub_config import DATA_DIR
import gate_ped

FILE = os.path.join(DATA_DIR, "wind-gate.json")
ALARM_DPS = (2, 3)                       # Wetterstation 1 C1/C2 „Windalarm“ (house_server._WEATHER_DP)
POLL = 5.0
QUIET = 1800.0                           # Alarm flattert, Tor schon zu → höchstens alle 30 min eine Mitteilung
STEPS = [{"pulse": "open"}, {"wait": 1.5}, {"pulse": "step"}, {"wait": 2.0}, {"pulse": "step"}]
PROBE_STEPS = [{"pulse": "open", "probe": True}, {"wait": 1.5}, {"pulse": "step"}, {"wait": 2.0}, {"pulse": "step"}]
PROBE_S = 2.5                            # so lange nach „öffnen“ auf den Motorstart warten (sonst: Tor stand ganz offen)
START_S = 5.0                            # Endprüfung: so lange nach dem letzten Impuls auf den Motorstart warten
PICO_POLL = 0.25
SPEED_DP = 1                             # Wetterstation „Windstärke“ in Knoten (house_server._WEATHER_DP)
KN_KMH = 1.852
DEFAULT = {"enabled": True, "gates": ["sued"], "source": "speed", "kmh": 50, "seconds": 60, "clear_min": 10}
OLD_KMH = 40                             # 2.66.8 (Michael 10.12.): Standard 40 → 50 km/h; gespeicherte 40 einmal auf 50


def migrate_kmh(cfg):
    """Gespeicherte Einstellung → Änderung für hub_config.update oder None. 40 km/h (alter Standard) → 50 km/h, einmalig."""
    cfg = cfg if isinstance(cfg, dict) else {}
    if cfg.get("kmh_v") == 2:
        return None
    ch = {"kmh_v": 2}
    if cfg.get("kmh") == OLD_KMH:
        ch["kmh"] = DEFAULT["kmh"]
    return ch


def plan(est, memo_same, closed_hint=None, pico=False):
    """→ (Schritte, Begründung). memo_same = seit dem letzten Wind-Schließen nicht bewegt (kein Befehl, kein Motorlauf);
    closed_hint = Begründung, wenn der Tor-Pico die letzte Fahrt als vollständige Zufahrt kennt; pico = Pico prüft mit."""
    if memo_same:
        return [], "schon beim letzten Windalarm geschlossen, seitdem nicht bewegt"
    if est.get("dir") == 0 and closed_hint:
        return [], closed_hint
    if est["known"] and est["dir"] == 0 and est["pos"] is not None:
        if est["pos"] <= gate_ped.CLOSED_EPS:
            return [], f"steht bei {est['pos']:.0%} → gilt als zu"
        if est["pos"] >= 0.99 and not pico:
            return [{"pulse": "step"}], "steht ganz offen → Start/Stop fährt zu"
    if est["dir"] == -1 and est["known"]:
        return [], "fährt schon zu"
    if pico:
        return list(PROBE_STEPS), "öffnen (Pico prüft, ob der Motor anläuft), anhalten, zufahren"
    return list(STEPS), "öffnen, anhalten, zufahren"


class WindGate:
    def __init__(self, gates, read_fn, push_fn, cfg_fn, sleep_fn=time.sleep, clock=time.time):
        self.gates, self.read_fn, self.push_fn, self.cfg_fn = gates, read_fn, push_fn, cfg_fn
        self.pico_fn = None                    # 2.66.8: key → GatePico (oder None)
        self.gate_push_fn = None               # 2.66.8: (Titel, Text) → Mitteilung Thema Tor
        self.sleep_fn, self.clock = sleep_fn, clock
        self._lock = threading.Lock()
        self._samples = []                     # [(Zeit, km/h)] fürs Fenster
        self._below = None                     # seit wann der Schnitt unter der Schwelle liegt (Alarm an)
        self.avg = None
        self.s = {"alarm": None, "since": None, "closed": {}, "last": None, "pushed": None}
        try:
            with open(FILE) as f:
                d = json.load(f)
            if isinstance(d, dict):
                self.s.update({k: d[k] for k in ("since", "closed", "last", "pushed") if k in d})
        except (OSError, ValueError):
            pass

    def _save(self):
        try:
            with open(FILE + ".tmp", "w") as f:
                json.dump(self.s, f, ensure_ascii=False)
            os.replace(FILE + ".tmp", FILE)
        except OSError:
            pass

    def cfg(self):
        c = dict(DEFAULT)
        try:
            c.update(self.cfg_fn() or {})
        except Exception:
            pass
        return c

    def read_alarm(self):
        """→ True/False, None = nicht lesbar."""
        if self.cfg().get("source", "speed") == "speed":
            try:
                v = self.read_fn(SPEED_DP)
            except Exception:
                v = None
            return self.speed_alarm(float(v) * KN_KMH if isinstance(v, (int, float)) else None)
        vals = []
        for dp in ALARM_DPS:
            try:
                vals.append(self.read_fn(dp))
            except Exception:
                vals.append(None)
        if any(v for v in vals if v is not None):
            return True
        return False if any(v is not None for v in vals) else None

    def speed_alarm(self, kmh, now=None):
        """Ein Messwert (km/h oder None) → Alarm True/False (None = zu wenig Daten). Schnitt über das Fenster."""
        c, now = self.cfg(), self.clock() if now is None else now
        win, lim = float(c.get("seconds") or 60), float(c.get("kmh") or DEFAULT["kmh"])
        clear = float(c.get("clear_min") or 10) * 60
        if kmh is not None:
            self._samples.append((now, kmh))
        self._samples = [(t, v) for t, v in self._samples if now - t <= win]
        if not self._samples:
            self.avg = None
            return None
        self.avg = round(sum(v for _, v in self._samples) / len(self._samples), 1)
        covered = now - self._samples[0][0] >= win * 0.8 and len(self._samples) >= 3
        if self.s["alarm"]:
            if self.avg >= lim:
                self._below = None
                return True
            self._below = self._below or now
            return not (now - self._below >= clear)
        self._below = None
        if covered and self.avg >= lim:
            print(f"[WIND] Schnitt {self.avg:.0f} km/h über {win:.0f} s ≥ {lim:.0f} km/h", flush=True)
            return True
        return False if covered else None

    # ---- Ablauf
    def check(self, alarm):
        """Neuer Messwert. Nur die steigende Flanke (auch nach Hub-Neustart mit Alarm an) löst aus."""
        prev = self.s["alarm"]
        if alarm is None:
            return None
        self.s["alarm"] = alarm
        if alarm and prev is not True:
            self.s["since"] = self.clock()
            self._save()
            print("[WIND] Windalarm" + (f" (Schnitt {self.avg:.0f} km/h)" if self.avg is not None else ""), flush=True)
            if self.cfg().get("enabled", True):
                return self.trigger("Windalarm")
            print("[WIND] Tor-Automatik aus (wind_gate.enabled)", flush=True)
        elif not alarm and prev:
            print("[WIND] Windalarm vorbei – Tor bleibt, wie es ist", flush=True)
        return None

    def trigger(self, by="Windalarm"):
        """Mitteilung + Tore schließen (läuft im Hintergrund). → {key: Begründung}"""
        gates = self.gates.gates()
        keys = [k for k in self.cfg().get("gates", []) if k in gates]
        out = {}
        todo = []
        for k in keys:
            g = gates[k]
            model = self.gates.model(g)
            est = model.estimate()
            gp = self._pico(k)
            if self._moved_unseen(k, model, gp):
                # Motor lief ohne Hub-/Taster-Befehl (Handsender/Funk) – Richtung unbekannt, Schätzung nicht glauben
                steps, why = list(PROBE_STEPS), "Motorlauf ohne Hub-Befehl seit dem letzten Schließen → Probe, anhalten, zufahren"
            else:
                steps, why = plan(est, self._memo_same(k, model, gp), self._closed_hint(gp), pico=gp is not None)
            out[k] = why
            print(f"[WIND] {g['name']}: geschätzt {gate_ped._fmt(est)} – {why}", flush=True)
            if steps:
                todo.append((k, g, steps))
        names_do = [g["name"] for _, g, _ in todo]
        names_ok = [gates[k]["name"] for k in keys if k not in [t[0] for t in todo]]
        if self.cfg().get("source", "speed") == "speed" and self.avg is not None:
            body = f"Wind im Schnitt {self.avg:.0f} km/h."
        else:
            body = "Die Wetterstation meldet Windalarm, Jalousien fahren hoch."
        if names_do:
            body += f" {' und '.join(names_do)} wird geschlossen."
        elif names_ok:
            body += f" {' und '.join(names_ok)} ist schon zu."
        last = self.s.get("last") or {}
        if todo or self.clock() - (last.get("pushed") or 0) > QUIET:
            try:
                self.push_fn("Starker Wind", body)
                self.s["pushed"] = self.clock()
            except Exception as e:
                print(f"[WIND] Mitteilung: {e}", flush=True)
        else:
            print("[WIND] Tor schon zu, Mitteilung vor Kurzem – keine neue", flush=True)
        self.s["last"] = {"at": self.clock(), "by": by, "result": out, "pushed": self.s.get("pushed")}
        self._save()
        for k, g, steps in todo:
            threading.Thread(target=self._close, args=(k, g, steps), daemon=True).start()
        return out

    # ---- 2.66.8: Tor-Pico
    def _pico(self, k):
        """GatePico des Tors, wenn er online ist und „Motor läuft“ meldet – sonst None (Ablauf wie früher)."""
        try:
            gp = self.pico_fn(k) if self.pico_fn else None
            if gp is None or not gp.online() or gp.motor_now() is None:
                return None
            return gp
        except Exception:
            return None

    def _memo_same(self, k, model, gp):
        memo = self.s["closed"].get(k) or {}
        if not memo:
            return False
        if "cmd_seen" not in memo:                               # Sperre aus 2.66.7 und älter
            return memo.get("seen") is not None and model.s.get("seen") == memo.get("seen")
        if model.s.get("cmd_seen") != memo["cmd_seen"]:
            return False                                         # seitdem ein Befehl über Hub/Taster
        try:
            if gp is not None and gp.ran_since(memo.get("at") or 0):
                return False                                     # Pico sah einen Motorlauf (auch Handsender)
        except Exception:
            pass
        return True

    def _moved_unseen(self, k, model, gp):
        """Seit dem Wind-Schließen kein Befehl über Hub/Taster, aber der Pico sah einen Motorlauf (Handsender/Funk)?"""
        memo = self.s["closed"].get(k) or {}
        if gp is None or "cmd_seen" not in memo or model.s.get("cmd_seen") != memo["cmd_seen"]:
            return False
        try:
            return bool(gp.ran_since(memo.get("at") or 0))
        except Exception:
            return False

    @staticmethod
    def _closed_hint(gp):
        """Letzte Fahrt laut Pico: Zufahrt, die ≥ 90 % der Fahrzeit lief → zu (auch wenn ohne Endschalter „gestoppt“)."""
        if gp is None:
            return None
        L = gp.learned or {}
        if L.get("pos") == "closed" and L.get("by") == "Windschutz":
            return None                                          # eigene Prüfung zählt nur über die Sperre
        ran = L.get("ran")
        if L.get("dir") == -1 and isinstance(ran, (int, float)) and ran >= 0.9 * gp.travel():
            return f"letzte Zufahrt lief {ran:.0f} s (≥ 90 % der Fahrzeit) → gilt als zu"
        return None

    def _wait_motor(self, gp, want, timeout):
        """Pico abfragen, bis „Motor läuft“ == want. → vergangene Sekunden oder None (Zeit um / Pico weg)."""
        t0 = self.clock()
        while True:
            r = gp.motor_now()
            if r is want:
                return self.clock() - t0
            if self.clock() - t0 >= timeout:
                return None
            self.sleep_fn(PICO_POLL)

    def _gate_push(self, title, body):
        fn = self.gate_push_fn or self.push_fn
        try:
            fn(title, body)
        except Exception as e:
            print(f"[WIND] Mitteilung: {e}", flush=True)

    def _close(self, k, g, steps):
        with self._lock:
            for _ in range(60):                         # Fußgänger-Ablauf am selben Tor erst fertig laufen lassen
                if not (self.gates.busy_fn and self.gates.busy_fn(g)):
                    break
                self.sleep_fn(2)
            lock = self.gates._locks.setdefault(k, threading.Lock())
            if not lock.acquire(timeout=120):
                print(f"[WIND] {g['name']}: Tor ist belegt – nicht geschlossen", flush=True)
                self._gate_push(f"{g['name']} evtl. offen", "Windalarm: Das Tor war belegt und wurde nicht geschlossen – bitte nachsehen.")
                return
            gp = self._pico(k)
            model = self.gates.model(g)
            final, ok, note = None, None, ""
            try:
                steps, i, n = list(steps), 0, 0
                while i < len(steps):
                    s = steps[i]
                    if "pulse" not in s:
                        self.sleep_fn(s["wait"])
                        i += 1
                        continue
                    self.gates.command_fn(g[s["pulse"]], {"trigger": True})   # durch den Hub → Schätzung
                    n += 1
                    if s.get("probe") and gp is not None:
                        t = self._wait_motor(gp, True, PROBE_S)
                        if t is None:                    # „öffnen“ wirkt nur bei ganz offenem Tor nicht
                            print(f"[WIND] {g['name']}: „öffnen“ ohne Motorlauf → Tor steht ganz offen → Start/Stop fährt zu",
                                  flush=True)
                            try:
                                model.sync(1.0, 0, "Windschutz: öffnen ohne Wirkung")
                            except Exception:
                                pass
                            steps, i = [{"pulse": "step"}], 0
                            continue
                        rest = (steps[i + 1].get("wait") or 0) - t if i + 1 < len(steps) else 0
                        if i + 1 < len(steps) and "wait" in steps[i + 1]:
                            i += 1                       # Wartezeit läuft schon seit dem Impuls
                            if rest > 0:
                                self.sleep_fn(rest)
                    i += 1
                final = "zu (ohne Rückmeldung)"
                if gp is not None:
                    st0 = (gp.status or {}).get("last_stop")
                    t_on = self._wait_motor(gp, True, START_S)
                    if t_on is None:
                        ok, note = False, "Nach dem letzten Impuls lief der Motor nicht an."
                    else:
                        t_run = self._wait_motor(gp, False, gp.travel() + 15)
                        try:
                            gp.poll_once()
                        except Exception:
                            pass
                        st1 = (gp.status or {}).get("last_stop")
                        if t_run is None:
                            ok, note = False, "Der Motor läuft noch nach mehr als der Fahrzeit."
                        elif st1 != st0 and st1:
                            ok, note = False, f"Die Fahrt wurde angehalten ({(st1 or {}).get('reason') or 'Stopp'})."
                        else:
                            ok, note = True, f"Motor lief {t_run:.0f} s und hielt von selbst an."
                    if ok:
                        final = "zu"
                        try:
                            gp.set_closed("Windschutz")
                        except Exception as e:
                            print(f"[WIND] Pico-Stellung: {e}", flush=True)
                        try:
                            model.sync(0.0, 0, "Windschutz")
                        except Exception as e:
                            print(f"[WIND] Torstellung: {e}", flush=True)
                    else:
                        final = "evtl. offen"
                self.s["closed"][k] = {"at": self.clock(), "seen": model.s.get("seen"), "cmd_seen": model.s.get("cmd_seen"),
                                       "result": final}
                self._save()
                print(f"[WIND] {g['name']}: {final} ({n} Impulse){' – ' + note if note else ''}", flush=True)
            except Exception as e:
                final, ok, note = "evtl. offen", False, str(e)
                print(f"[WIND] {g['name']}: {e}", flush=True)
            finally:
                lock.release()
            if ok is False:
                self._gate_push(f"{g['name']} evtl. offen", f"Windschutz: {note} Bitte am Tor nachsehen.")
            elif ok:
                self._gate_push(f"{g['name']} geschlossen", f"Windschutz hat das Tor geschlossen (Tor-Pico: {note})")
            else:
                self._gate_push(f"{g['name']} geschlossen", "Windschutz hat das Tor geschlossen (ohne Rückmeldung vom Tor-Pico).")

    def loop(self, interval=POLL):
        def run():
            time.sleep(20)
            while True:
                try:
                    self.check(self.read_alarm())
                except Exception as e:
                    print(f"[WIND] {e}", flush=True)
                time.sleep(interval)
        threading.Thread(target=run, daemon=True).start()

    def info(self):
        return {"alarm": self.s["alarm"], "since": self.s["since"], "config": self.cfg(), "last": self.s["last"], "avgKmh": self.avg,
                "closed": self.s["closed"]}
