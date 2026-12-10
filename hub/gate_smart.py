"""Tor Süd / Tor Nord „zu“ – schlau, mit der geschätzten Torstellung aus gate_ped.GateModel.

Jedes Tor hat zwei LUXOR-Impuls-Ausgänge: „öffnen“ (fährt immer auf, bei offenem Tor wirkungslos) und „schließen“
(eigentlich Start/Stop/Zu: stoppt eine Fahrt, aus dem Stand fährt es andersherum als zuletzt).

  zu:  aus der Schätzung – offen → ein Start/Stop-Impuls; fährt auf → stoppen und zufahren; schon zu oder fährt
       schon zu → nichts; Stellung unsicher (lange kein Hub-Befehl, Handsender, Zentral aus) → öffnen, anhalten, zufahren.

Für Szenen und Siri gibt es je Tor drei Geräte (Typ Tor, nur mit Tor-Recht): gate:<key>:auf|stopp|zu.
Michael 9.12.: einfache Szenen Auf / Stopp / Zu je Tor. Die Stellung kommt jetzt vom Tor-Pico (Motor an/aus):
  auf:   offen oder fährt schon auf → nichts, sonst „öffnen“-Impuls.
  stopp: nur wenn der Tor-Pico „Motor läuft“ meldet → ein Start/Stop-Impuls (im Stand würde er das Tor starten).
  fuss:  Michael 10.12.: Fußgänger-Button je Tor auf der Tor-Karte (kein Szenen-Gerät). Süd → der bestehende
         Fußgänger-Ablauf (gate_ped.Pedestrian, auch über den Tor-Pico); Nord → gleiche Planung (gate_ped.plan) aus
         der Nord-Schätzung/Pico-Nord-Stellung über die Nord-KNX-Ausgänge, gleiche Spaltzeit.
Einstellung in gate-smart.json (wird beim ersten Mal aus den LUXOR-Namen „Tor außen/innen öffnen/schließen“ belegt;
Michael 20.11.: Süd = außen, Nord = innen):

  {"gates": {"sued": {"name": "Tor Süd", "open": "lx:…", "step": "lx:…", "travel": 40}, "nord": {…}},
   "scenes": true}       # Szenen „Tor Süd zu“, „Tor Nord zu“ einmal angelegt
"""
import json
import os
import threading
import time

from hub_config import DATA_DIR
import gate_ped

FILE = os.path.join(DATA_DIR, "gate-smart.json")
PREFIX = "gate:"
# Welche LUXOR-Tore Süd und Nord sind (Name enthält dieses Wort + „öffnen“/„schließen“)
# Michael 20.11.: in den Szenen waren Süd und Nord vertauscht → Süd = außen, Nord = innen (2.11. war andersherum)
SIDES = {"nord": ("Tor Nord", "innen"), "sued": ("Tor Süd", "außen")}
SIDES_VERSION = 2                      # gate-smart.json mit älterer Belegung wird einmal umgetauscht


def swap_sides(cfg):
    """Alte Belegung (Nord = außen) → neue: die LUXOR-Ausgänge von sued und nord tauschen, Namen bleiben.
    Szenen und Siri zeigen weiter auf gate:sued:zu / gate:nord:zu und fahren damit jetzt das richtige Tor."""
    gates = cfg.get("gates") or {}
    old = {k: dict(gates.get(k) or {}) for k in ("sued", "nord")}
    new = dict(gates)
    for k, other in (("sued", "nord"), ("nord", "sued")):
        if not old[other].get("open"):
            new.pop(k, None)
            continue
        g = {kk: vv for kk, vv in old[other].items() if kk != "name"}
        g["name"] = old[k].get("name") or SIDES[k][0]
        new[k] = g
    out = dict(cfg)
    out["gates"] = new
    out["sides"] = SIDES_VERSION
    return out


def plan_open(est):
    """„Tor auf“ → (Impulse, Begründung). Der „öffnen“-Ausgang fährt immer auf (bei offenem Tor wirkungslos)."""
    if est.get("dir") == 1:
        return [], "fährt schon auf"
    if est.get("known") and est.get("pos") is not None and est["pos"] >= 0.99 and est.get("dir") in (0, None):
        return [], "ist schon offen"
    return [{"pulse": "open"}], "öffnen"


def plan_stop(running):
    """„Tor Stopp“ → (Impulse, Begründung). running = Tor-Pico frisch gelesen (True/False/None = unbekannt)."""
    if running is True:
        return [{"pulse": "step"}], "fährt → anhalten"
    if running is False:
        return [], "steht schon"
    raise RuntimeError("Stopp geht nur, wenn der Tor-Pico erreichbar ist (sonst könnte der Impuls das Tor starten)")


def plan_close(est, travel, stale=gate_ped.STALE):
    """„Tor zu“ aus der Schätzung → (Impulse/Wartezeiten, Begründung)."""
    pos, d, age = est["pos"], est["dir"], est.get("age")
    if d == -1:
        return [], "fährt schon zu"
    if d == 1:
        return [{"pulse": "step"}, {"wait": 1.0}, {"pulse": "step"}], "fährt auf → anhalten, zufahren"
    # 26.11. Michael: bekannte Stellung (auch per Wandtaster mitgelesen) gilt immer, nicht nur 10 min.
    if not est["known"]:
        # Michael 17.11.: „Tor Süd zu“ tat bei unsicherer Stellung nichts (2.11.-Regel „vermutlich zu“) → jetzt Michaels
        # schnellster Weg: öffnen, kurz anhalten, zufahren. Aus zu/Spalt/halb offen/in Fahrt endet das zu; ein
        # geschlossenes Tor öffnet nur 1,5 s. (Früher: erst ganz auf, dann zu – öffnete 40 s.)
        return ([{"pulse": "open"}, {"wait": 1.5}, {"pulse": "step"}, {"wait": 2.0}, {"pulse": "step"}],
                "Stellung unsicher → öffnen, anhalten, zufahren")
    if pos <= gate_ped.CLOSED_EPS:                     # 2.66.8: ≤ 5 % = zu (gestoppte Zufahrt steht ohne Endschalter auf 3 %)
        return [], "ist schon zu"
    if est["last"] == 1 or pos >= 0.99:
        return [{"pulse": "step"}], f"steht bei {pos:.0%} → zufahren"
    # steht nach einer Zufahrt halb offen: Start/Stop würde auffahren → öffnen, anhalten, zufahren
    return ([{"pulse": "open"}, {"wait": 1.0}, {"pulse": "step"}, {"wait": 1.0}, {"pulse": "step"}],
            f"steht bei {pos:.0%} → anhalten, zufahren")


class SmartGates:
    ACTS = (("auf", "auf"), ("stopp", "Stopp"), ("zu", "zu"))

    def __init__(self, command_fn, struct_fn=None, busy_fn=None, sleep_fn=time.sleep, running_fn=None):
        self.command_fn, self.struct_fn, self.sleep_fn = command_fn, struct_fn, sleep_fn
        self.running_fn = running_fn           # key → Tor-Pico „Motor läuft“ (frisch) True/False/None
        self.busy_fn = busy_fn                 # → True, wenn der Fußgänger-Ablauf läuft (gleiches Tor nicht stören)
        self._locks = {}
        self.ped_fn = None                     # (key, g) → Funktion(who) für den bestehenden Fußgänger-Ablauf (Süd) oder None
        self.ped_cfg_fn = None                 # → {"gap": s, "stale": s} vom Fußgänger-Ablauf (Spaltzeit, „vermutlich zu“)
        self.blocked_fn = None                 # → Grund, warum gerade kein Ablauf starten darf (Panik) oder None
        self._sent = {}                        # Ausgang → Zeit des letzten Hub-Impulses (eigene Impulse beim Mitlesen ignorieren)

    # ---- Einstellung
    def load(self):
        try:
            with open(FILE) as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = {}
        cfg.setdefault("gates", {})
        if cfg["gates"] and cfg.get("sides", 1) < SIDES_VERSION:
            cfg = swap_sides(cfg)
            self.save(cfg)
            print(f"[TOR] Tor Süd/Nord getauscht: {cfg['gates']}", flush=True)
        if not cfg["gates"] and self.struct_fn:
            found = self._detect()
            if found:
                cfg["gates"] = found
                cfg["sides"] = SIDES_VERSION
                self.save(cfg)
                print(f"[TOR] Tor Süd/Nord aus LUXOR-Namen belegt: {found}", flush=True)
        return cfg

    def save(self, cfg):
        with open(FILE + ".tmp", "w") as f:
            json.dump(cfg, f, indent=1, ensure_ascii=False)
        os.replace(FILE + ".tmp", FILE)

    def _detect(self):
        from devices import device_index
        try:
            idx = device_index(self.struct_fn())
        except Exception:
            return {}
        out = {}
        for key, (name, word) in SIDES.items():
            g = {"name": name, "travel": gate_ped.TRAVEL}
            for did, d in idx.items():
                n = d["name"].lower()
                if d["kind"] == "gate" and word in n and "tor" in n:
                    if "öffnen" in n:
                        g["open"] = did
                    elif "schließen" in n:
                        g["step"] = did
            if g.get("open") and g.get("step"):
                out[key] = g
        return out

    def gates(self):
        return {k: g for k, g in self.load()["gates"].items() if g.get("open") and g.get("step")}

    def model(self, g):
        return gate_ped.model_for(g["open"], lambda: float(g.get("travel") or gate_ped.TRAVEL))

    # ---- Schätzung nachführen (jeder Tor-Impuls über den Hub)
    def observe(self, did, by=""):
        """→ True, wenn did zu einem Tor Süd/Nord gehört (dann ist die Schätzung schon nachgeführt)."""
        for g in self.gates().values():
            role = "open" if did == g["open"] else "step" if did == g["step"] else None
            if role:
                self._sent[did] = time.time()
                m = self.model(g)
                m.observe(role, by)
                print(f"[TOR] {g['name']}: Impuls {role} → geschätzt {gate_ped._fmt(m.estimate())}", flush=True)
                return True
        return False

    # ---- Wandtaster / LUXOR-Szenen mitlesen (7.11.: Status-Datenpunkt geht pro Druck ~0,5–1 s auf an)
    def watch(self, read_fn, interval=0.25, own_window=3.0):
        """read_fn(device_id) → True/False/None (StatusOnOff). Jede steigende Flanke an einem Tor-Ausgang, die nicht
        von einem Hub-Impuls kommt, ist ein Tastendruck am Haus → Schätzung nachführen. Den Handsender sieht man so nicht."""
        def loop():
            prev = {}
            while True:
                try:
                    for g in self.gates().values():
                        for role in ("open", "step"):
                            did = g[role]
                            on = read_fn(did)
                            if on is True and prev.get(did) is False:
                                if time.time() - self._sent.get(did, 0) > own_window:
                                    m = self.model(g)
                                    m.observe(role, "Taster")
                                    print(f"[TOR] {g['name']}: Taster {role} → geschätzt {gate_ped._fmt(m.estimate())}",
                                          flush=True)
                            if on is not None:
                                prev[did] = on
                except Exception as e:
                    print(f"[TOR] Taster mitlesen: {e}", flush=True)
                    time.sleep(5)
                time.sleep(interval)
        threading.Thread(target=loop, daemon=True).start()

    def note_sent(self, did):
        """Der Hub schickt gleich selbst einen Impuls an did (vor dem Schreiben aufrufen)."""
        self._sent[did] = time.time()

    def forget_all(self):
        for g in self.gates().values():
            self.model(g).forget()

    # ---- Geräte für Szenen/Siri
    def virtual(self):
        """[(Raum-Gerät „öffnen“, virtuelles Gerät)] – kommen in den Raum des Tors."""
        out = []
        for key, g in self.gates().items():
            for act, word in self.ACTS:
                out.append((g["open"], {"id": f"{PREFIX}{key}:{act}", "name": f"{g['name']} {word}",
                                        "kind": "gate", "restricted": True}))
        return out

    def pedestrian(self, key, by=""):
        """Fußgänger für Tor key → {ok, why, seconds}. Busy-Sperre wie auf/zu."""
        g = self.gates().get(key)
        if not g:
            raise KeyError(key)
        lock = self._locks.setdefault(key, threading.Lock())
        if lock.locked():
            raise RuntimeError(f"{g['name']}: läuft schon")
        if self.busy_fn and self.busy_fn(g):
            raise RuntimeError("Fußgänger-Ablauf läuft gerade – bitte warten")
        start = self.ped_fn(key, g) if self.ped_fn else None
        if start is not None:                  # Tor Süd: bestehender Ablauf (gate_ped.Pedestrian, ggf. Tor-Pico)
            try:
                r = start(by)
            except ValueError as e:            # z. B. Ablauf nicht bestätigt, Panik
                raise RuntimeError(str(e))
            return {"ok": True, "why": r.get("why") or "", "seconds": r.get("seconds") or 0}
        blocked = self.blocked_fn() if self.blocked_fn else None
        if blocked:
            raise RuntimeError(blocked)
        pc = (self.ped_cfg_fn() if self.ped_cfg_fn else None) or {}
        gap = float(pc.get("gap") or 3.5)
        stale = float(pc.get("stale") or gate_ped.STALE)
        if not lock.acquire(blocking=False):
            raise RuntimeError(f"{g['name']}: läuft schon")
        try:
            est = self.model(g).estimate()
            steps, why = gate_ped.plan(est, float(g.get("travel") or gate_ped.TRAVEL), gap, stale)
        except Exception:
            lock.release()
            raise
        try:
            self.model(g).mark_pedestrian()
        except Exception:
            pass
        print(f"[TOR] {g['name']} Fußgänger ({by or 'Befehl'}): geschätzt {gate_ped._fmt(est)} – {why}", flush=True)

        def bg():
            try:
                self._run(g, steps, gap_replan=True)
            except Exception as e:
                print(f"[TOR] {g['name']} Fußgänger: {e}", flush=True)
                try:
                    self.model(g).forget()     # Impuls fehlgeschlagen → ob er wirkte, weiß der Hub nicht
                except Exception:
                    pass
            finally:
                lock.release()
        threading.Thread(target=bg, daemon=True).start()
        return {"ok": True, "why": why, "seconds": round(sum(s.get("wait", 0) for s in steps), 1)}

    def command(self, vid, by=""):
        try:
            _, key, act = vid.split(":")
            g = self.gates()[key]
        except (ValueError, KeyError):
            raise KeyError(vid)
        if act == "fuss":
            return self.pedestrian(key, by)
        if act not in ("auf", "stopp", "zu"):
            raise KeyError(vid)
        if act != "stopp" and self.busy_fn and self.busy_fn(g):
            raise RuntimeError("Fußgänger-Ablauf läuft gerade – bitte warten")
        lock = self._locks.setdefault(key, threading.Lock())
        if not lock.acquire(blocking=False):
            raise RuntimeError(f"{g['name']}: läuft schon")
        m = self.model(g)
        est = m.estimate()
        try:
            if act == "auf":
                steps, why = plan_open(est)
            elif act == "stopp":
                running = None
                if self.running_fn:
                    try:
                        running = self.running_fn(key)
                    except Exception as e:
                        print(f"[TOR] {g['name']}: Tor-Pico lesen: {e}", flush=True)
                steps, why = plan_stop(running)
            else:
                steps, why = plan_close(est, float(g.get("travel") or gate_ped.TRAVEL))
        except Exception:
            lock.release()
            raise
        print(f"[TOR] {g['name']} {act} ({by or 'Befehl'}): geschätzt {gate_ped._fmt(est)} – {why}", flush=True)
        if not any("wait" in s for s in steps):
            try:
                self._run(g, steps)
            finally:
                lock.release()
        else:
            def bg():
                try:
                    self._run(g, steps)
                except Exception as e:
                    print(f"[TOR] {g['name']} {act}: {e}", flush=True)
                finally:
                    lock.release()
            threading.Thread(target=bg, daemon=True).start()
        return {"ok": True, "why": why, "seconds": sum(s.get("wait", 0) for s in steps)}

    def _run(self, g, steps, gap_replan=False):
        steps, i, opened_at, replanned, m = list(steps), 0, None, False, self.model(g)
        while i < len(steps):
            s = steps[i]
            if gap_replan and not replanned and opened_at is not None and gate_ped.is_gap_stop(steps, i) \
                    and gate_ped.open_failed(m, opened_at):
                replanned = True                       # 2.66.7: Tor stand offen → zufahren, dann Spalt
                steps = gate_ped.replan_open_failed(steps, i, steps[i - 1]["wait"],
                                                    float(g.get("travel") or gate_ped.TRAVEL))
                print(f"[TOR] {g['name']} Fußgänger: „öffnen“ ohne Wirkung → neu: zufahren, dann Spalt", flush=True)
                s = steps[i]
            if "pulse" in s:
                self.command_fn(g[s["pulse"]], {"trigger": True})     # läuft durch den Hub → observe()
                if s["pulse"] == "open":
                    opened_at = m.clock() - 0.5
            elif "wait_closed" in s:
                waited = 0.0
                while waited < s["wait_closed"] and not (waited >= 3 and gate_ped.closed_now(m)):
                    self.sleep_fn(0.25)
                    waited += 0.25
            else:
                self.sleep_fn(s["wait"])
            i += 1

    # ---- Szenen „Tor Süd zu“, „Tor Nord zu“ einmal anlegen (danach frei änderbar oder löschbar)
    SCENES_VERSION = 1                         # Szenen nur für „zu“ (Michael 9.12.: Auf/Stopp/Zu als Tor-Karte in der App)

    def seed_scenes(self, scenes):
        cfg = self.load()
        done = cfg.get("scenes")
        done = 1 if done is True else int(done or 0)
        if done >= self.SCENES_VERSION or not self.gates():
            return False
        names = {s.get("name", "").strip().lower() for s in scenes.scenes}
        icon = next((s.get("icon") for s in scenes.scenes if "tor" in s.get("name", "").lower() and s.get("icon")), None)
        for _, v in self.virtual():
            if not v["id"].endswith(":zu"):
                continue                           # auf/Stopp: nur Geräte (Siri, eigene Szenen) + Tor-Karte, keine Szene
            if v["name"].lower() not in names:
                sc = {"name": v["name"], "actions": [{"fid": v["id"], "name": v["name"], "on": True}]}
                if icon:
                    sc["icon"] = icon
                scenes.upsert(sc)
                print(f"[TOR] Szene „{v['name']}“ angelegt", flush=True)
        cfg["scenes"] = self.SCENES_VERSION
        self.save(cfg)
        return True
