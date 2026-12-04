"""Backofen-Startzeit (seit 2.65): Home-Connect-Programm zu einer festen Uhrzeit starten.

Home Connect bietet für Backöfen keine „Fertig um"-Option und Startverzögerung nicht bei jedem Modell.
Darum merkt sich der Hub den Auftrag und startet das Programm zur Startzeit selbst (mit Temperatur + Dauer,
der Ofen schaltet nach der Dauer von allein ab). „Fertig um" = Startzeit aus Fertig-Zeit minus Dauer.

Voraussetzung: am Ofen ist „Fernstart" aktiv. Bosch schaltet ihn ab, wenn die Tür innerhalb von 15 Minuten
geöffnet wird, und spätestens nach 24 Stunden → Startzeit höchstens 24 h voraus; geht Fernstart vorher aus,
kommt sofort eine Warnung. Aufträge liegen in DATA_DIR/oven-timer.json (übersteht Neustarts).
"""
import json
import os
import threading
import time

from hub_config import DATA_DIR

FILE = os.path.join(DATA_DIR, "oven-timer.json")
MAX_AHEAD = 24 * 3600          # Fernstart gilt bei Bosch höchstens 24 h
LATE_OK = 15 * 60              # Hub war aus? bis 15 min nach der Startzeit noch starten, danach nicht mehr
DURATION_KEY = "BSH.Common.Option.Duration"


class OvenTimer:
    def __init__(self, homeconnect, notify=None, start_thread=True):
        self.hc = homeconnect
        self.notify = notify or (lambda title, body: None)    # (Titel, Text) → Mitteilung
        self._lock = threading.Lock()
        self.jobs = self._load()
        if start_thread:
            threading.Thread(target=self._loop, daemon=True).start()

    def _load(self):
        try:
            with open(FILE) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self):
        tmp = FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.jobs, f)
        os.replace(tmp, FILE)

    def _dev(self, ha_id):
        return (self.hc.appliances or {}).get(ha_id) or {}

    def _name(self, ha_id):
        return self._dev(ha_id).get("name") or "Backofen"

    # ------------------------------------------------------------------ Auftrag anlegen / löschen
    def schedule(self, ha_id, key, options=None, start_at=None, ready_at=None, duration=None, program_name=None,
                 by="", now=None):
        """Startzeit (start_at) ODER Fertig-Zeit (ready_at) + Dauer in Sekunden. Gibt den Auftrag zurück."""
        now = time.time() if now is None else now
        if not key:
            raise ValueError("Bitte ein Programm wählen")
        opts = {k: v for k, v in (options or {}).items() if v is not None
                and not str(k).endswith(("StartInRelative", "FinishInRelative"))}
        if duration is None and opts.get(DURATION_KEY) is not None:
            duration = opts[DURATION_KEY]
        if duration is not None:
            duration = int(float(duration))
            if duration < 60:
                raise ValueError("Die Dauer muss mindestens 1 Minute sein")
            opts[DURATION_KEY] = duration
        if ready_at is not None:
            if not duration:
                raise ValueError("Für „Fertig um“ bitte eine Dauer einstellen")
            start_at = float(ready_at) - duration
        if start_at is None:
            raise ValueError("Bitte eine Startzeit angeben")
        start_at = float(start_at)
        if start_at < now + 60:
            raise ValueError("Die Startzeit liegt in der Vergangenheit – bei „Fertig um“ ist die Dauer zu lang")
        if start_at > now + MAX_AHEAD:
            raise ValueError("Höchstens 24 Stunden im Voraus – so lange hält der Fernstart am Ofen")
        dev = self._dev(ha_id)
        if dev and dev.get("connected") is False:
            raise ValueError(f"{self._name(ha_id)} ist offline")
        if dev and not dev.get("remoteStart"):
            raise ValueError("Bitte am Backofen zuerst „Fernstart“ aktivieren (Tür danach zu lassen)")
        job = {"haId": ha_id, "name": self._name(ha_id), "key": key,
               "program": program_name or key.split(".")[-1], "options": opts,
               "startAt": int(start_at), "readyAt": int(start_at + duration) if duration else None,
               "duration": duration, "mode": "ready" if ready_at is not None else "start",
               "status": "geplant", "by": by, "created": int(now), "warned": False}
        with self._lock:
            self.jobs[ha_id] = job
            self._save()
        print(f"[OFEN-TIMER] {job['name']}: {job['program']} um {time.strftime('%H:%M', time.localtime(start_at))}"
              f" ({by})", flush=True)
        return dict(job)

    def cancel(self, ha_id):
        with self._lock:
            job = self.jobs.pop(ha_id, None)
            self._save()
        return job

    def get(self, ha_id):
        j = self.jobs.get(ha_id)
        return dict(j) if j else None

    # ------------------------------------------------------------------ Ablauf
    def tick(self, now=None):
        now = time.time() if now is None else now
        for ha_id, job in list(self.jobs.items()):
            st = job.get("status")
            if st == "geplant":
                dev = self._dev(ha_id)
                hhmm = time.strftime("%H:%M", time.localtime(job["startAt"]))
                if now >= job["startAt"]:
                    if now - job["startAt"] > LATE_OK:
                        self._finish(job, "verpasst", "Startzeit verpasst (Hub war nicht erreichbar)")
                        self.notify(f"{job['name']}: nicht gestartet",
                                    f"Die Startzeit {hhmm} wurde verpasst. Bitte am Ofen starten.")
                        continue
                    self._start(job)
                elif dev and dev.get("remoteStart") is False and not job.get("warned"):
                    job["warned"] = True
                    with self._lock:
                        self._save()
                    self.notify(f"{job['name']}: Fernstart ist aus",
                                f"Start um {hhmm} klappt so nicht. Bitte am Ofen wieder „Fernstart“ aktivieren.")
                elif dev and dev.get("remoteStart") and job.get("warned"):
                    job["warned"] = False                      # wieder aktiviert → bei erneutem Aus wieder warnen
                    with self._lock:
                        self._save()
            elif now - job.get("startAt", now) > 12 * 3600:   # erledigt/fehlgeschlagen → nach 12 h aufräumen
                with self._lock:
                    self.jobs.pop(ha_id, None)
                    self._save()

    def _start(self, job):
        try:
            self.hc.start(job["haId"], job["key"], job.get("options") or None)
        except Exception as e:
            msg = str(e)[:200]
            self._finish(job, "fehler", msg)
            print(f"[OFEN-TIMER] {job['name']}: Start fehlgeschlagen: {msg}", flush=True)
            self.notify(f"{job['name']}: Start fehlgeschlagen",
                        "Fernstart war wohl nicht mehr aktiv (Tür geöffnet oder 24 h vorbei). " + msg)
            return
        self._finish(job, "gestartet", None)
        print(f"[OFEN-TIMER] {job['name']}: {job['program']} gestartet", flush=True)
        ready = (" – fertig um " + time.strftime("%H:%M", time.localtime(time.time() + job["duration"]))) \
            if job.get("duration") else ""
        self.notify(f"{job['name']} startet", f"{job['program']}{ready}.")

    def _finish(self, job, status, error):
        job.update(status=status, startedAt=int(time.time()))
        if error:
            job["error"] = error
        with self._lock:
            self._save()

    def _loop(self):
        while True:
            time.sleep(15)
            try:
                self.tick()
            except Exception as e:
                print(f"[OFEN-TIMER] {e}", flush=True)
