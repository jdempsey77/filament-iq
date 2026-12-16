"""Filament IQ consumption harness (IN-1494): the REAL ams_print_usage_sync + runout_tracker (+ ams_rfid_reconcile,
IN-1804) apps driven through a scenario timeline, with only the edges fake (Home Assistant, Spoolman over urllib, the
clock). See README.md here.
"""

from __future__ import annotations

import datetime as _real_datetime
import io
import json
import os
import re
import sys
import types
import urllib.error
import urllib.request
import zlib

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_APPS = os.path.join(_REPO, "apps")
if _APPS not in sys.path:
    sys.path.insert(0, _APPS)

# The apps import `hassapi`: tests/conftest.py installs the one fake for every test module (IN-1502). The harness
# subclasses override every Hass API the apps call (get_state, entity_exists, set_state, listen_state, listen_event,
# run_in, call_service, log).

from filament_iq import ams_print_usage_sync as _usage_mod  # noqa: E402
from filament_iq import runout_tracker as _runout_mod  # noqa: E402
from filament_iq import ams_rfid_reconcile as _reconcile_mod  # noqa: E402

PREFIX = "p1s_your_printer_serial"
SPOOLMAN_URL = "http://192.0.2.1:7912"
EPOCH = 1_795_000_000.0          # fake clock start (late 2026); any value works
FUEL_GAUGE_SLOTS = (1, 2, 3, 4, 5, 6)   # the HA package defines fuel gauge sensors for these only
ALL_SLOTS = (1, 2, 3, 4, 5, 6, 7, 8)
AMS_UNITS = [                    # as in the live apps.yaml: AMS 2 Pro 1-4, three HT 5-7, external 8
    {"type": "ams_2_pro", "ams_index": 0, "slots": [1, 2, 3, 4]},
    {"type": "ams_ht", "ams_index": 128, "slots": [5]},
    {"type": "ams_ht", "ams_index": 129, "slots": [6]},
    {"type": "ams_ht", "ams_index": 130, "slots": [7]},
    {"type": "external", "slots": [8]},
]
SLOT_TO_AMS_TRAY = {1: (0, 0), 2: (0, 1), 3: (0, 2), 4: (0, 3), 5: (128, 0), 6: (129, 0), 7: (130, 0), 8: (255, 0)}
# Spoolman location of a spool reconcile has bound to the slot (build_slot_mappings' canonical names)
SLOT_LOCATION = {1: "AMS1_Slot1", 2: "AMS1_Slot2", 3: "AMS1_Slot3", 4: "AMS1_Slot4", 5: "AMS128_Slot1",
                 6: "AMS129_Slot1", 7: "AMS130_Slot1", 8: "External"}
NO_TAG = "0000000000000000"
NO_UUID = "0" * 32
ALERT_SERVICES = ("persistent_notification/create", "script/notify_jerry")
# The end-of-print summary push (_send_notification) is routine, not an alert.
SUMMARY_TITLES = ("\u2705 Print Complete", "\u274c Print Failed", "\u26a0\ufe0f Print Cancelled")


# ── clock ────────────────────────────────────────────────────────────────────────────────────────────────

class FakeClock:
    def __init__(self, start=EPOCH):
        self.now = float(start)

    def time(self):
        return self.now

    def iso(self):
        return _real_datetime.datetime.fromtimestamp(self.now, _real_datetime.timezone.utc).isoformat()


def _datetime_module(clock):
    """A stand-in for the `datetime` module whose datetime.utcnow()/now() read the fake clock."""

    class _DT(_real_datetime.datetime):
        @classmethod
        def utcnow(cls):
            return _real_datetime.datetime.fromtimestamp(clock.now, _real_datetime.timezone.utc).replace(tzinfo=None)

        @classmethod
        def now(cls, tz=None):
            d = _real_datetime.datetime.fromtimestamp(clock.now, _real_datetime.timezone.utc)
            return d.astimezone(tz) if tz else d.replace(tzinfo=None)

    return types.SimpleNamespace(datetime=_DT, timedelta=_real_datetime.timedelta,
                                 timezone=_real_datetime.timezone, date=_real_datetime.date)


class _FakeTime(types.ModuleType):
    """The time module on the fake clock: time/monotonic/sleep are faked, everything else is the real module's."""

    def __init__(self, clock):
        super().__init__("time")
        self.time = clock.time
        self.monotonic = clock.time
        self.sleep = lambda s: None

    def __getattr__(self, name):
        import time as _t
        return getattr(_t, name)


def _time_module(clock):
    return _FakeTime(clock)


# ── Spoolman ─────────────────────────────────────────────────────────────────────────────────────────────

class _Resp(io.BytesIO):
    """What urlopen returns: a readable body, a status, a context manager (BytesIO already is one)."""

    def __init__(self, body, status=200):
        super().__init__(json.dumps(body).encode())
        self.status = status


class FakeSpoolman:
    """In-memory Spoolman. remaining = initial - used, like Spoolman (no clamp at 0)."""

    def __init__(self, harness):
        self.h = harness
        self.spools = {}
        self.writes = []          # every PUT /use and PATCH: {print, kind, spool_id, body, t}

    def add(self, spool_id, remaining_g, initial_g, filament, lot_nr, location="AMS"):
        self.spools[spool_id] = {
            "id": spool_id,
            "initial_weight": float(initial_g),
            "used_weight": round(float(initial_g) - float(remaining_g), 2),
            "remaining_weight": float(remaining_g),
            "filament": dict(filament),
            "filament_id": filament.get("id"),
            "lot_nr": lot_nr,
            "location": location,
            "archived": False,
            "extra": {},
            "comment": "",
        }

    def _set_remaining(self, spool, remaining):
        spool["remaining_weight"] = round(float(remaining), 2)
        spool["used_weight"] = round(spool["initial_weight"] - spool["remaining_weight"], 2)

    def urlopen(self, req, timeout=None):
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        method = req.get_method() if isinstance(req, urllib.request.Request) else "GET"
        path = url[len(SPOOLMAN_URL):] if url.startswith(SPOOLMAN_URL) else url
        body = None
        if isinstance(req, urllib.request.Request) and req.data:
            body = json.loads(req.data.decode())
        path_only = path.split("?")[0]
        if method == "GET" and path_only in ("/api/v1/health", "/api/v1/info"):
            return _Resp({"status": "healthy"})
        if method == "GET" and path_only == "/api/v1/spool":
            return _Resp([dict(s) for s in self.spools.values()])
        mf = re.fullmatch(r"/api/v1/filament/(\d+)", path_only)
        if mf and method == "PATCH":      # reconcile's colour sync on bind
            fid = int(mf.group(1))
            for s in self.spools.values():
                if s["filament"].get("id") == fid:
                    s["filament"].update(body)
            self.writes.append({"print": self.h.current_print, "kind": "filament_patch", "filament_id": fid,
                                "body": dict(body), "t": self.h.clock.now - EPOCH, "app": self.h.caller()})
            return _Resp({"id": fid, **body})
        m = re.fullmatch(r"/api/v1/spool/(\d+)(/use)?", path_only)
        if not m:
            raise urllib.error.URLError(f"fake spoolman: no route {method} {path}")
        spool = self.spools.get(int(m.group(1)))
        if spool is None:
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)
        if method == "GET" and not m.group(2):
            return _Resp(dict(spool))
        if method == "PUT" and m.group(2):
            use = float(body.get("use_weight", 0))
            self._set_remaining(spool, spool["remaining_weight"] - use)
            self.writes.append({"print": self.h.current_print, "kind": "use", "spool_id": spool["id"],
                                "grams": use, "t": self.h.clock.now - EPOCH, "app": self.h.caller()})
            return _Resp(dict(spool))
        if method == "PATCH" and not m.group(2):
            before = {k: spool.get(k) for k in body}
            if "used_weight" in body:
                before["remaining_weight"] = spool["remaining_weight"]
            if "remaining_weight" in body:
                self._set_remaining(spool, body["remaining_weight"])
            elif "used_weight" in body:
                self._set_remaining(spool, spool["initial_weight"] - float(body["used_weight"]))
            for k, v in body.items():
                if k not in ("remaining_weight", "used_weight"):
                    spool[k] = v
            self.writes.append({"print": self.h.current_print, "kind": "patch", "spool_id": spool["id"],
                                "body": dict(body), "before": before, "t": self.h.clock.now - EPOCH,
                                "app": self.h.caller()})
            return _Resp(dict(spool))
        raise urllib.error.URLError(f"fake spoolman: no route {method} {path}")


# ── Home Assistant ───────────────────────────────────────────────────────────────────────────────────────

class FakeHA:
    def __init__(self, clock, spoolman):
        self.clock = clock
        self.spoolman = spoolman
        self.entities = {}        # entity_id -> {"state", "attributes", "last_changed"}
        self.listeners = []       # (app, callback, entity, attribute, kwargs)
        self.timers = []          # [due, seq, app, callback, kwargs]
        self._seq = 0
        self.alerts = []          # {"service", "title", "message", "t"}
        self.summaries = []       # end-of-print summary pushes
        self.service_calls = []

    # state ---------------------------------------------------------------------------------------------
    def _derived(self, entity_id):
        m = re.fullmatch(r"sensor\.p1s_tray_(\d)_fuel_gauge_remaining", entity_id)
        if m:
            slot = int(m.group(1))
            if slot not in FUEL_GAUGE_SLOTS:
                return None
            attrs = self.entities.get(tray_entity(slot), {}).get("attributes", {})
            try:
                g = float(attrs.get("tray_weight") or 0) * float(attrs.get("remain") or 0) / 100
            except (TypeError, ValueError):
                g = 0.0
            return {"state": str(round(max(0.0, g), 1)), "attributes": {}, "last_changed": self.clock.iso()}
        m = re.fullmatch(r"sensor\.ams_slot_(\d)_remaining_g", entity_id)
        if m:
            sid = self._spool_id(int(m.group(1)))
            spool = self.spoolman.spools.get(sid)
            g = round(spool["remaining_weight"]) if spool else 0
            return {"state": str(g), "attributes": {}, "last_changed": self.clock.iso()}
        m = re.fullmatch(r"sensor\.spoolman_spool_(\d+)", entity_id)
        if m:
            spool = self.spoolman.spools.get(int(m.group(1)))
            if spool is None:
                return None
            fil = spool["filament"]
            return {"state": str(spool["remaining_weight"]),
                    "attributes": {"remaining_weight": spool["remaining_weight"], "color_hex": fil.get("color_hex"),
                                   "material": fil.get("material"), "filament_material": fil.get("material")},
                    "last_changed": self.clock.iso()}
        return None

    def _spool_id(self, slot):
        try:
            return int(self.entities.get(f"input_text.ams_slot_{slot}_spool_id", {}).get("state") or 0)
        except ValueError:
            return 0

    def _record(self, entity_id):
        return self.entities.get(entity_id) or self._derived(entity_id)

    def get_state(self, entity_id, attribute=None):
        rec = self._record(entity_id)
        if rec is None:
            return None
        if attribute is None:
            return rec["state"]
        if attribute == "all":
            return {"entity_id": entity_id, "state": rec["state"], "attributes": dict(rec["attributes"]),
                    "last_changed": rec["last_changed"], "last_updated": rec["last_changed"]}
        if attribute in ("last_changed", "last_updated"):
            return rec["last_changed"]
        return rec["attributes"].get(attribute)

    def set(self, entity_id, state=None, attributes=None, replace_attributes=False):
        """Set a state and/or attributes, then fire the listeners that care (in registration order)."""
        old = self.entities.get(entity_id)
        old_all = self.get_state(entity_id, "all") if old else None
        new = {"state": old["state"] if old else "unknown",
               "attributes": {} if (replace_attributes or not old) else dict(old["attributes"]),
               "last_changed": old["last_changed"] if old else self.clock.iso()}
        if state is not None:
            new["state"] = str(state)
        if attributes:
            new["attributes"].update(attributes)
        if old is None or new["state"] != old["state"]:
            new["last_changed"] = self.clock.iso()
        self.entities[entity_id] = new
        new_all = self.get_state(entity_id, "all")
        for app, cb, ent, attr, kw in list(self.listeners):
            if ent != entity_id:
                continue
            if attr is None:
                o, n = (old["state"] if old else None), new["state"]
            elif attr == "all":
                o, n = old_all, new_all
                if o is not None and o["state"] == n["state"] and o["attributes"] == n["attributes"]:
                    continue
            else:
                o = old["attributes"].get(attr) if old else None
                n = new["attributes"].get(attr)
            if o == n:
                continue
            cb(entity_id, attr, o, n, kw)

    # services ------------------------------------------------------------------------------------------
    def call_service(self, service, **kw):
        service = service.replace(".", "/")
        self.service_calls.append({"service": service, "t": self.clock.now - EPOCH, **kw})
        if service == "input_text/set_value":
            self.set(kw["entity_id"], str(kw.get("value", "")))
        elif service == "input_boolean/turn_on":
            self.set(kw["entity_id"], "on")
        elif service == "input_boolean/turn_off":
            self.set(kw["entity_id"], "off")
        elif service in ALERT_SERVICES or service.startswith("notify/"):
            if kw.get("title") in SUMMARY_TITLES:
                self.summaries.append({"title": kw.get("title"), "message": kw.get("message", "")})
                return
            self.alerts.append({"service": service, "title": kw.get("title", ""), "message": kw.get("message", ""),
                                "t": self.clock.now - EPOCH})

    # timers --------------------------------------------------------------------------------------------
    def run_in(self, app, callback, delay, kwargs, every=None):
        """A timer [due, seq, app, callback, kwargs, every]; `every` (seconds) makes it repeat (run_every)."""
        self._seq += 1
        self.timers.append([self.clock.now + float(delay), self._seq, app, callback, kwargs, every])
        return f"timer_{self._seq}"

    def cancel_timer(self, handle):
        seq = int(str(handle).split("_")[-1])
        self.timers = [t for t in self.timers if t[1] != seq]

    def drop_app(self, app):
        """AppDaemon stopping an app: its listeners and timers go away."""
        self.listeners = [x for x in self.listeners if x[0] is not app]
        self.timers = [t for t in self.timers if t[2] is not app]

    def advance_to(self, t_abs):
        """Run every timer due up to t_abs in due order (a timer may schedule more), then set the clock."""
        while True:
            due = sorted((t for t in self.timers if t[0] <= t_abs), key=lambda t: (t[0], t[1]))
            if not due:
                break
            tmr = due[0]
            self.timers.remove(tmr)
            if tmr[5]:
                self.timers.append([tmr[0] + float(tmr[5]), tmr[1], tmr[2], tmr[3], tmr[4], tmr[5]])
            self.clock.now = max(self.clock.now, tmr[0])
            tmr[3](dict(tmr[4]))
        self.clock.now = max(self.clock.now, t_abs)


def tray_entity(slot):
    if slot == 8:
        return f"sensor.{PREFIX}_externalspool_external_spool"
    ams, idx = SLOT_TO_AMS_TRAY[slot]
    unit = 1 if ams == 0 else ams
    return f"sensor.{PREFIX}_ams_{unit}_tray_{idx + 1}"


def _bind_app(cls):
    """Subclass an app so every Hass API call goes to the harness's FakeHA."""

    class Bound(cls):
        def __init__(self, ha, name, args):
            try:
                super().__init__(None, name, None, args, None, None, None)
            except TypeError:
                pass
            self.args = args
            self.name = name
            self._ha = ha
            self.logs = []

        def get_state(self, entity_id=None, attribute=None, **kw):
            return self._ha.get_state(entity_id, attribute)

        def entity_exists(self, entity_id, namespace=None, **kw):
            return entity_id in self._ha.entities

        def set_state(self, entity_id, state=None, attributes=None, **kw):
            self._ha.set(entity_id, state, attributes)

        def listen_state(self, callback, entity=None, attribute=None, **kw):
            self._ha.listeners.append((self, callback, entity, attribute, kw))
            return f"listen_{len(self._ha.listeners)}"

        def listen_event(self, callback, event=None, **kw):
            return "event_listener"

        def run_in(self, callback, delay, **kw):
            return self._ha.run_in(self, callback, delay, kw)

        def run_every(self, callback, start, interval, **kw):
            if isinstance(start, _real_datetime.datetime):
                first = max(0.0, (start - self.datetime()).total_seconds())
            else:
                first = float(interval)
            return self._ha.run_in(self, callback, first, kw, every=float(interval))

        def datetime(self, *a, **kw):
            """AppDaemon's self.datetime(): naive, on the fake clock."""
            return _real_datetime.datetime.fromtimestamp(self._ha.clock.now, _real_datetime.timezone.utc).replace(
                tzinfo=None)

        def cancel_timer(self, handle, *a, **kw):
            self._ha.cancel_timer(handle)

        def call_service(self, service, **kw):
            return self._ha.call_service(service, **kw)

        def log(self, msg, level="INFO", *a, **kw):
            self.logs.append((self._ha.clock.now - EPOCH, level, str(msg)))

    Bound.__name__ = f"Harness{cls.__name__}"
    return Bound


# ── scenario runner ──────────────────────────────────────────────────────────────────────────────────────

def _hex(color):
    return str(color).lstrip("#").upper()[:6]


class Harness:
    def __init__(self, scenario, tmpdir):
        self.sc = scenario
        self.tmp = str(tmpdir)
        self.clock = FakeClock()
        self.current_print = None
        self.spoolman = FakeSpoolman(self)
        self.ha = FakeHA(self.clock, self.spoolman)
        self.cache_dir = os.path.join(self.tmp, "ha-bambulab", "prints", "cache")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.data_dir = os.path.join(self.tmp, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        # IN-1804: also run the real ams_rfid_reconcile app (opt-in per scenario, see README)
        self.reconcile_on = bool(scenario.get("reconcile", False))
        self.reconcile = None
        self.apps = []            # the running app instances
        self._old_logs = []       # (app name, log lines) of instances stopped by a restart
        self.restarts = 0

    # setup ---------------------------------------------------------------------------------------------
    def _seed_entities(self):
        ha = self.ha
        ha.set("input_boolean.filament_iq_enabled", "on")
        ha.set(f"sensor.{PREFIX}_print_status", "idle")
        ha.set(f"sensor.{PREFIX}_task_name", "")
        ha.set(f"sensor.{PREFIX}_gcode_file_downloaded", "")
        ha.set(f"sensor.{PREFIX}_print_weight", "0")
        ha.set(f"sensor.{PREFIX}_print_progress", "0")
        ha.set(f"sensor.{PREFIX}_active_tray", "none", {"ams_index": None, "tray_index": None})
        for slot in ALL_SLOTS:
            ha.set(f"input_text.ams_slot_{slot}_spool_id", "0")
            ha.set(f"input_boolean.ams_slot_{slot}_ran_out", "off")
            ha.set(tray_entity(slot), "Empty", self._empty_tray_attrs())
        if self.reconcile_on:
            # the helpers ha-config/packages/filament_iq.yaml declares for reconcile (missing ones make it skip writes)
            ha.set("input_boolean.filament_iq_print_active", "off")
            ha.set("input_boolean.filament_iq_nonrfid_enabled", "on")
            ha.set("input_boolean.filament_iq_startup_suppress_swap", "off")
            ha.set("input_text.filament_iq_last_printer_serial", "your_printer_serial")
            ha.set("input_text.filament_iq_reconciler_status", "")
            ha.set("input_button.filament_iq_reconcile_now", "unknown")
            for slot in ALL_SLOTS:
                for h in ("expected_spool_id", "expected_color_hex", "status", "unbound_reason", "tray_signature",
                          "rfid_pending_until", "presentation_state"):
                    ha.set(f"input_text.ams_slot_{slot}_{h}", "0" if h == "expected_spool_id" else "")
        for s in self.sc.get("slots", []):
            self._load_slot(s)

    @staticmethod
    def _empty_tray_attrs():
        return {"empty": True, "active": False, "tag_uid": NO_TAG, "tray_uuid": NO_UUID, "remain": 0,
                "tray_weight": 0, "remain_enabled": True, "color": "#00000000", "type": "", "name": ""}

    def _load_slot(self, s):
        slot = int(s["slot"])
        spool_id = int(s["spool_id"])
        rfid = bool(s.get("rfid", False))
        material = s.get("material", "PLA")
        color = _hex(s.get("color", "FFFFFF"))
        filament_id = s.get("filament_id", f"GFL{material[:2].upper()}")
        tray_weight = float(s.get("tray_weight", 1000))
        initial = float(s.get("initial_g", tray_weight if rfid else 1000))
        if rfid:
            remaining = float(s.get("spoolman_remaining_g", tray_weight * float(s["remain"]) / 100))
            uuid = s.get("tray_uuid") or f"{spool_id:032X}"
            lot_nr = uuid
        else:
            remaining = float(s["spoolman_remaining_g"])
            lot_nr = f"{material}|{filament_id}|{color}"
            if self.reconcile_on:      # reconcile's own lot_nr format (_build_lot_sig): lower case
                lot_nr = lot_nr.lower()
        filament = {"id": int(s.get("filament_db_id", 1000 + zlib.crc32(f"{material}|{color}".encode()) % 1000)),
                    "name": s.get("name", f"Fake {material} {color}"), "material": material,
                    "color_hex": color, "vendor": {"name": "Fake"}}
        if spool_id not in self.spoolman.spools:
            # With reconcile on, a loaded spool is already bound: Spoolman location = the slot's canonical location
            self.spoolman.add(spool_id, remaining, initial, filament, lot_nr,
                              location=SLOT_LOCATION[slot] if self.reconcile_on else "AMS")
        attrs = {"empty": False, "active": False, "type": material, "color": f"#{color}FF",
                 "name": filament["name"], "filament_id": filament_id, "remain_enabled": True}
        if rfid:
            attrs.update({"tag_uid": s.get("tag_uid", f"{spool_id:016X}"), "tray_uuid": s.get("tray_uuid") or f"{spool_id:032X}",
                          "remain": int(s["remain"]), "tray_weight": tray_weight})
        else:
            attrs.update({"tag_uid": NO_TAG, "tray_uuid": NO_UUID, "remain": -1, "tray_weight": 0})
        self.ha.set(tray_entity(slot), filament["name"], attrs, replace_attributes=True)
        self.ha.set(f"input_text.ams_slot_{slot}_spool_id", str(spool_id))
        if self.reconcile_on:          # the helpers as reconcile leaves a bound slot
            self.ha.set(f"input_text.ams_slot_{slot}_expected_spool_id", str(spool_id))
            self.ha.set(f"input_text.ams_slot_{slot}_status", "OK" if rfid else "NON_RFID_REGISTERED")
            self.ha.set(f"input_text.ams_slot_{slot}_unbound_reason", "")
            if rfid:
                self.ha.set(f"input_text.ams_slot_{slot}_tray_signature", attrs["tray_uuid"].upper())

    def _start_apps(self):
        args = {
            "module": "filament_iq.ams_print_usage_sync", "class": "AmsPrintUsageSync", "enabled": True,
            "spoolman_url": SPOOLMAN_URL, "printer_serial": "YOUR_PRINTER_SERIAL", "printer_model": "p1s",
            "printer_ip": "", "dry_run": False, "min_consumption_g": 2, "max_consumption_g": 1000,
            "threemf_enabled": True, "printer_ftps_port": 990,
            "lifecycle_phase1_enabled": True, "lifecycle_phase2_enabled": True, "lifecycle_phase3_enabled": True,
            "weight_reconcile_enabled": True, "bambulab_cache_path": self.cache_dir + "/",
            "data_dir": self.data_dir, "ams_units": AMS_UNITS, "notify_service": "mobile_app_YOUR_DEVICE",
        }
        args.update(self.sc.get("usage_args", {}))
        self.usage = _bind_app(_usage_mod.AmsPrintUsageSync)(self.ha, "ams_print_usage_sync", args)
        self.usage.initialize()
        rargs = {"enabled": True, "printer_serial": "YOUR_PRINTER_SERIAL", "printer_model": "p1s",
                 "data_dir": self.data_dir, "ams_units": AMS_UNITS, "startup_delay_seconds": 15}
        self.runout = _bind_app(_runout_mod.RunoutTracker)(self.ha, "ams_runout_tracker", rargs)
        self.runout.initialize()
        self.apps = [self.usage, self.runout]
        if self.reconcile_on:
            # Mirrors the live ams_rfid_reconcile block (apps.yaml.example + the live values: debounce 3 s, safety
            # poll 600 s, strict_mode_reregister false, evidence log on), with every file path inside tmp_path.
            cargs = {
                "module": "filament_iq.ams_rfid_reconcile", "class": "AmsRfidReconcile", "enabled": True,
                "spoolman_url": SPOOLMAN_URL, "printer_serial": "YOUR_PRINTER_SERIAL", "printer_model": "p1s",
                "ams_units": AMS_UNITS, "startup_delay_seconds": 60, "startup_wait_helpers_seconds": 420,
                "startup_probe_helper_entity": "input_text.ams_slot_1_spool_id", "debounce_seconds": 3,
                "safety_poll_seconds": 600, "strict_mode_reregister": False,
                "evidence_log_path": os.path.join(self.tmp, "ams_rfid_reconcile_evidence.log"),
                "debug_logs": False, "color_distance_threshold": 90,
                "reconcile_button_entity": "input_button.filament_iq_reconcile_now",
                "nonrfid_enabled_entity": "input_boolean.filament_iq_nonrfid_enabled",
                "last_mapping_json_path": os.path.join(self.tmp, "filament_iq", "filament_iq_last_mapping.json"),
                "startup_suppress_swap_entity": "input_boolean.filament_iq_startup_suppress_swap",
                "data_dir": self.data_dir, "notify_service": "mobile_app_YOUR_DEVICE",
            }
            cargs.update(self.sc.get("reconcile_args", {}))
            self.reconcile = _bind_app(_reconcile_mod.AmsRfidReconcile)(self.ha, "ams_rfid_reconcile", cargs)
            self.reconcile.initialize()
            self.apps.append(self.reconcile)

    def _stop_apps(self):
        """AppDaemon going down: every app loses its listeners, timers and in-memory state. HA's states (helpers,
        sensors), Spoolman and the files in data_dir stay."""
        for app in self.apps:
            self.ha.drop_app(app)
            self._old_logs.append((app.name, list(app.logs)))
            self._close_evidence(app)
        self.apps = []

    @staticmethod
    def _close_evidence(app):
        lg = getattr(app, "_evidence_logger", None)
        if lg is not None:
            for hd in list(lg.handlers):
                hd.close()
                lg.removeHandler(hd)

    def caller(self):
        """Name of the app whose code made the current Spoolman call ('' if none)."""
        f = sys._getframe(1)
        while f is not None:
            obj = f.f_locals.get("self")
            if obj is not None and obj in self.apps:
                return obj.name
            f = f.f_back
        return ""

    # events --------------------------------------------------------------------------------------------
    def _set_active(self, slot):
        e = f"sensor.{PREFIX}_active_tray"
        if slot is None:
            self.ha.set(e, "none", {"ams_index": None, "tray_index": None})
            return
        ams, idx = SLOT_TO_AMS_TRAY[int(slot)]
        for s in ALL_SLOTS:
            if self.ha.entities[tray_entity(s)]["attributes"].get("active"):
                self.ha.set(tray_entity(s), attributes={"active": False})
        self.ha.set(tray_entity(int(slot)), attributes={"active": True})
        name = self.ha.entities[tray_entity(int(slot))]["state"]
        self.ha.set(e, name, {"ams_index": ams, "tray_index": idx})

    def _write_3mf(self, task, filaments):
        lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<config>", "  <plate>"]
        for i, f in enumerate(filaments):
            lines.append(
                f'    <filament id="{i}" used_g="{float(f["used_g"]):.2f}" used_m="{float(f.get("used_m", 0)):.2f}" '
                f'color="#{_hex(f["color"])}FF" type="{f.get("material", "PLA")}" '
                f'tray_info_idx="{f.get("filament_id", "GFL99")}"/>')
        lines += ["  </plate>", "</config>"]
        path = os.path.join(self.cache_dir, f"1-{task}.slice_info.config")
        with open(path, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        os.utime(path, (self.clock.now, self.clock.now))

    def _event(self, ev):
        kind = ev["event"]
        ha = self.ha
        st = f"sensor.{PREFIX}_print_status"
        if kind == "print_start":
            self.current_print = ev.get("label", ev["task"])     # writes are tagged with it
            for s in ev.get("slots", []):      # spools loaded/changed between prints
                self._load_slot(s)
            if ev.get("threemf") is not None:
                self._write_3mf(ev["task"], ev["threemf"])
            ha.set(f"sensor.{PREFIX}_task_name", ev["task"])
            ha.set(f"sensor.{PREFIX}_gcode_file_downloaded", f"1-{ev['task']}.gcode")
            total = sum(float(f["used_g"]) for f in ev.get("threemf") or [])
            ha.set(f"sensor.{PREFIX}_print_weight", str(ev.get("print_weight_g", round(total, 2))))
            ha.set(f"sensor.{PREFIX}_print_progress", "0")
            ha.set(st, "prepare")
            ha.set(st, "running")
            self._set_active(ev.get("active_slot"))
        elif kind == "active_slot":
            self._set_active(ev["slot"])
        elif kind == "rfid":
            ha.set(tray_entity(int(ev["slot"])), attributes={"remain": int(ev["remain"])})
        elif kind == "progress":
            ha.set(f"sensor.{PREFIX}_print_progress", str(ev["pct"]))
        elif kind == "runout":
            # The AMS reports the tray empty and drops its RFID data (scenario may keep the tag: keep_tag=true),
            # then feeds the continuation tray, if any.
            slot = int(ev["slot"])
            attrs = {"empty": True, "remain": 0}
            if not ev.get("keep_tag", False):
                attrs.update({"tag_uid": NO_TAG, "tray_uuid": NO_UUID, "tray_weight": 0})
            if not ev.get("keep_filament_info", False):
                attrs.update({"color": "#00000000", "type": "", "name": ""})
            ha.set(tray_entity(slot), "Empty", attrs)
            if ev.get("to") is not None:
                self._set_active(None)
                self._set_active(int(ev["to"]))
        elif kind == "offline":
            ha.set(st, "unavailable")
            ha.set(f"sensor.{PREFIX}_active_tray", "unavailable", {"ams_index": None, "tray_index": None})
        elif kind == "online":
            ha.set(st, ev.get("status", "running"))
            if ev.get("active_slot") is not None:
                self._set_active(ev["active_slot"])
        elif kind in ("pause", "resume", "idle"):
            ha.set(st, {"pause": "pause", "resume": "running", "idle": "idle"}[kind])
        elif kind == "end":
            ha.set(st, ev["status"])
            self._set_active(None)
        elif kind == "restart":
            # IN-1804: AppDaemon restarts. `down_s` seconds pass with no app running (timers due then are lost),
            # then every app is built again from its args and initialize() runs (rehydrate from data_dir + helpers).
            self._stop_apps()
            self.ha.advance_to(self.clock.now + float(ev.get("down_s", 30)))
            self.restarts += 1
            self._start_apps()
        elif kind == "tray":
            # IN-1804: set any tray attributes directly (remain, tag_uid, tray_uuid, empty, ...); `state` too.
            attrs = dict(ev.get("attributes") or {})
            ha.set(tray_entity(int(ev["slot"])), ev.get("state"), attrs)
        elif kind == "remove":
            # IN-1804: the spool is pulled out of the slot. The tray reads Empty with zero tag/uuid and no filament
            # info (what a bare {"id": n} tray report resolves to in ha-bambulab); the active tray is not touched.
            ha.set(tray_entity(int(ev["slot"])), "Empty", self._empty_tray_attrs(), replace_attributes=True)
        else:
            raise ValueError(f"unknown event {kind!r}")

    def patch_edges(self, monkeypatch):
        """Point Spoolman (urllib) and the usage app's clock at the fakes."""
        monkeypatch.setattr(urllib.request, "urlopen", self.spoolman.urlopen)
        monkeypatch.setattr(_usage_mod, "time", _time_module(self.clock))
        monkeypatch.setattr(_usage_mod, "datetime", _datetime_module(self.clock))
        monkeypatch.setattr(_reconcile_mod, "time", _time_module(self.clock))
        monkeypatch.setattr(_reconcile_mod, "datetime", _datetime_module(self.clock))
        # gate follow-up on #169: reconcile also does `import time` inside functions (the RFID identity-stuck
        # tracker, the pending-confirmation window); both call only time.time(). That import gets the real module,
        # so its time() is put on the fake clock for the run (C code and names bound earlier are not affected).
        import time as _real_time_mod
        monkeypatch.setattr(_real_time_mod, "time", self.clock.time)

    def run(self, monkeypatch):
        self.patch_edges(monkeypatch)
        self._seed_entities()
        self._start_apps()
        # runout tracker startup_init, app settle; with reconcile, also its startup pass (60 s delay + debounce)
        self.ha.advance_to(self.clock.now + (90 if self.reconcile_on else 20))
        t0 = self.clock.now
        last = 0.0
        for ev in sorted(self.sc["timeline"], key=lambda e: float(e["t"])):
            self.ha.advance_to(t0 + float(ev["t"]))
            self._event(ev)
            last = float(ev["t"])
        self.ha.advance_to(t0 + last + float(self.sc.get("settle_s", 300)))   # deferred RFID reconcile (60 s)
        for app in self.apps:
            self._close_evidence(app)
        return self.result()

    # result --------------------------------------------------------------------------------------------
    def result(self):
        charged, per_print = {}, {}
        for w in self.spoolman.writes:
            if w["kind"] != "use":
                continue
            charged[w["spool_id"]] = round(charged.get(w["spool_id"], 0.0) + w["grams"], 2)
            pp = per_print.setdefault(w["print"], {})
            pp[w["spool_id"]] = round(pp.get(w["spool_id"], 0.0) + w["grams"], 2)
        methods = {}
        usage_logs = [ln for name, logs in self._old_logs if name == self.usage.name for ln in logs] + self.usage.logs
        for _, _, msg in usage_logs:
            m = re.search(r"USAGE_PATCHED slot=\d+ spool_id=(\d+) consumption_g=\S+ method=(\S+)", msg)
            if m:
                methods.setdefault(int(m.group(1)), []).append(m.group(2))
        spools = {sid: {"remaining_g": s["remaining_weight"], "location": s["location"], "archived": s["archived"]}
                  for sid, s in self.spoolman.spools.items()}
        # IN-1805 2b-1: the Disagree + owed ledger the usage app keeps in data_dir.
        try:
            ledger = json.loads(open(os.path.join(self.data_dir, "disagree.json")).read())
        except (OSError, ValueError):
            ledger = {}
        owed = {int(k): round(sum(float(o["g"]) for o in v.get("owed", [])), 2) for k, v in ledger.items()}
        return {"charged": charged, "per_print": per_print, "methods": methods, "spools": spools,
                "alerts": list(self.ha.alerts), "writes": list(self.spoolman.writes),
                "owed": owed, "disagree": sorted(int(k) for k in ledger)}

    def all_logs(self):
        """(t, app name, level, message) for every app instance, including those stopped by a restart, in t order."""
        rows = [(t, name, lvl, msg) for name, logs in self._old_logs for t, lvl, msg in logs]
        rows += [(t, app.name, lvl, msg) for app in self.apps for t, lvl, msg in app.logs]
        return sorted(rows, key=lambda r: r[0])

    def log_text(self):
        short = {"ams_print_usage_sync": "usage", "ams_runout_tracker": "runout", "ams_rfid_reconcile": "recon"}
        return "\n".join(f"{t:8.1f} {short.get(n, n):6} {lvl:7} {msg}" for t, n, lvl, msg in self.all_logs()
                         if not (lvl == "DEBUG" and n == "ams_rfid_reconcile"))


NO_WRITE_KINDS = ("use", "remaining", "location", "archived", "lot_nr", "any")


def forbidden_writes(writes, spool_id, kinds):
    """IN-1804 "should NOT write": the writes to spool_id that `kinds` forbid.
    use = a PUT /use of any non-zero grams; remaining = a PATCH that changes remaining_weight or used_weight;
    location = a PATCH that changes location (re-writing the same value is not a change); archived = a PATCH that
    archives it; lot_nr = a PATCH that changes lot_nr; any = any of these or any other changing PATCH."""
    kinds = set(kinds)
    unknown = kinds - set(NO_WRITE_KINDS)
    if unknown:
        raise ValueError(f"no_write: unknown kind(s) {sorted(unknown)}; use {NO_WRITE_KINDS}")
    out = []
    for w in writes:
        if w.get("spool_id") != spool_id:
            continue
        if w["kind"] == "use":
            if abs(float(w["grams"])) > 1e-6 and kinds & {"use", "any"}:
                out.append(w)
            continue
        body, before = w.get("body") or {}, w.get("before") or {}
        changed = {k for k in body if body[k] != before.get(k)}
        hit = False
        if kinds & {"remaining", "any"} and changed & {"remaining_weight", "used_weight"}:
            hit = True
        if kinds & {"location", "any"} and "location" in changed:
            hit = True
        if kinds & {"archived", "any"} and body.get("archived") and "archived" in changed:
            hit = True
        if kinds & {"lot_nr", "any"} and "lot_nr" in changed:
            hit = True
        if "any" in kinds and changed:
            hit = True
        if hit:
            out.append(w)
    return out


def describe_write(w):
    if w["kind"] == "use":
        return f"PUT /use {w['grams']:.2f} g"
    before = w.get("before") or {}
    return "PATCH " + ", ".join(f"{k}: {before.get(k)!r} -> {v!r}" for k, v in (w.get("body") or {}).items())


def check(scenario, res):
    """Compare a result to the scenario's `expect` block. Returns a list of human-readable mismatches."""
    exp = scenario["expect"]
    tol = float(exp.get("tolerance_g", 1.0))
    bad = []
    for sid, want in (exp.get("charged") or {}).items():
        got = res["charged"].get(int(sid), 0.0)
        if abs(got - float(want)) > tol:
            bad.append(f"spool {sid}: charged {got:.2f} g, expected {float(want):.2f} g (±{tol:g})")
    if exp.get("charged") is not None:
        for sid, got in res["charged"].items():
            if str(sid) not in exp["charged"] and abs(got) > tol:
                bad.append(f"spool {sid}: charged {got:.2f} g, expected nothing")
    for label, want_map in (exp.get("per_print") or {}).items():
        got_map = res["per_print"].get(label, {})
        for sid, want in want_map.items():
            got = got_map.get(int(sid), 0.0)
            if abs(got - float(want)) > tol:
                bad.append(f"print {label} spool {sid}: charged {got:.2f} g, expected {float(want):.2f} g (±{tol:g})")
    for sid, want in (exp.get("remaining_g") or {}).items():
        got = res["spools"][int(sid)]["remaining_g"]
        if abs(got - float(want)) > tol:
            bad.append(f"spool {sid}: remaining {got:.2f} g after, expected {float(want):.2f} g (±{tol:g})")
    for sid in exp.get("emptied", []):
        s = res["spools"][int(sid)]
        if s["remaining_g"] > tol or s["location"] != "Empty":
            bad.append(f"spool {sid}: expected zeroed and location Empty, got {s['remaining_g']:.2f} g, "
                       f"location {s['location']}")
    for sid in exp.get("not_emptied", []):
        s = res["spools"][int(sid)]
        if s["location"] == "Empty" or s["archived"]:
            bad.append(f"spool {sid}: marked Empty/archived but it did not run out")
    for sid, want in (exp.get("methods") or {}).items():
        got = res["methods"].get(int(sid), [])
        if want not in got:
            bad.append(f"spool {sid}: method {got or 'none'}, expected {want}")
    for sid, want in (exp.get("location") or {}).items():
        got = res["spools"][int(sid)]["location"]
        if got != want:
            bad.append(f"spool {sid}: location {got!r} after, expected {want!r}")
    for sid, kinds in (exp.get("no_write") or {}).items():
        for w in forbidden_writes(res["writes"], int(sid), kinds):
            bad.append(f"spool {sid}: forbidden write at t={w['t']:.0f} (print {w['print']}, app {w.get('app') or '?'}):"
                       f" {describe_write(w)}")
    for sid, want in (exp.get("owed") or {}).items():
        got = res.get("owed", {}).get(int(sid), 0.0)
        if abs(got - float(want)) > tol:
            bad.append(f"spool {sid}: owed {got:.2f} g in the Disagree ledger, expected {float(want):.2f} g (±{tol:g})")
    if exp.get("disagree") is not None:
        got, want = res.get("disagree", []), sorted(int(x) for x in exp["disagree"])
        if got != want:
            bad.append(f"open Disagree records {got}, expected {want}")
    allowed = [a.lower() for a in exp.get("alerts", [])]
    optional = [a.lower() for a in exp.get("alerts_allowed", [])]    # may be sent, not required
    for a in res["alerts"]:
        if not any(x in (a["title"] + " " + a["message"]).lower() for x in allowed + optional):
            bad.append(f"unexpected alert at t={a['t']:.0f}: {a['service']} {a['title']!r}")
    for want in allowed:
        if not any(want in (a["title"] + " " + a["message"]).lower() for a in res["alerts"]):
            bad.append(f"expected an alert matching {want!r}, none sent")
    return bad
