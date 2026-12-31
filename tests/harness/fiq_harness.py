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
# IN-1871: prove.sh runs today's harness against the app code of another commit. FIQ_HARNESS_APPS names that
# commit's exported apps/ directory; it goes first on the path and any filament_iq already imported is dropped.
_APPS_OVERRIDE = os.environ.get("FIQ_HARNESS_APPS", "").strip()
if _APPS_OVERRIDE:
    _APPS = os.path.abspath(_APPS_OVERRIDE)
    for _m in [m for m in sys.modules if m == "filament_iq" or m.startswith("filament_iq.")]:
        del sys.modules[_m]
    if _APPS in sys.path:
        sys.path.remove(_APPS)
    sys.path.insert(0, _APPS)
elif _APPS not in sys.path:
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
ADDON_RESTART_S = 20      # IN-1873: how long the AppDaemon add-on takes to come back after hassio/addon_restart
SLOT_TO_AMS_TRAY = {1: (0, 0), 2: (0, 1), 3: (0, 2), 4: (0, 3), 5: (128, 0), 6: (129, 0), 7: (130, 0), 8: (255, 0)}
# Spoolman location of a spool reconcile has bound to the slot (build_slot_mappings' canonical names)
SLOT_LOCATION = {1: "AMS1_Slot1", 2: "AMS1_Slot2", 3: "AMS1_Slot3", 4: "AMS1_Slot4", 5: "AMS128_Slot1",
                 6: "AMS129_Slot1", 7: "AMS130_Slot1", 8: "External"}
NO_TAG = "0000000000000000"
NO_UUID = "0" * 32
# P1 12-31: a loaded tray with no filament set (a non-RFID spool never set, or a Bambu spool before its tag is read),
# exactly as the live P1S reported it (state Empty). Blank tag ids, not the all-zero NO_TAG / NO_UUID of a non-RFID
# tray with a filament set: print-ops tolerates the zeros (is_non_rfid), so a zero fake hid the live bug.
UNTYPED_STATE = "Empty"


# IN-2072: the tray attribute forms the HA recorder really holds (sweep 12-26 10:55 to 12-31 01:34, README "Tray
# states"). The HA state is the name. Attr `state` is an int: 0 empty, 3 loaded (AMS, HT), 8 external. An empty tray
# has blank ids and int numbers; a typed tray has its numbers as strings (bed/dry temps, dry time, tray_weight,
# nozzle temps) and a float k_value. There is no tray_info_idx attribute: the preset id is in filament_id. `exists`
# is a bool on the AMS 2 Pro and (since home-assistant-config#143) the HT; the external spool has none.
K_VALUE = 0.01999999955296
EXTERNAL_SLOT = 8


def real_empty_tray(slot, exists=True):
    """An empty tray (S1 exists true, S3 exists false; HT S22 / S21 / S14 with exists None). The external spool's
    empty form was never seen: assumed the same with attr state 8, no exists, remain_enabled false."""
    a = {"type": "Empty", "name": "Empty", "empty": True, "unknown": False, "state": 0, "active": False,
         "filament_id": "", "tag_uid": "", "tray_uuid": "", "remain": -1, "remain_enabled": True, "ctype": 0,
         "color": "#00000000", "cols": [], "bed_temp": 0, "dry_temp": 0, "dry_time": 0, "tray_weight": 0,
         "nozzle_temp_min": 0, "nozzle_temp_max": 0, "k_value": 0}
    if slot == EXTERNAL_SLOT:
        a.update(state=8, remain_enabled=False)
    elif exists is not None:
        a["exists"] = exists
    return a


def real_typed_tray(slot, type_, name, color, filament_id, tag_uid=NO_TAG, tray_uuid=NO_UUID, remain=-1,
                    tray_weight="0", nozzle=("190", "240"), exists=True):
    """A loaded tray with a filament set (S2/S5/S13 zero ids, S4/S9/S10 a real tag; HT S15-S20; external S23)."""
    color = str(color).upper()
    a = dict(real_empty_tray(slot, exists), type=type_, name=name, empty=False, state=3, filament_id=filament_id,
             tag_uid=tag_uid, tray_uuid=tray_uuid, remain=remain, color=color, cols=[color], bed_temp="0",
             dry_temp="0", dry_time="0", tray_weight=str(tray_weight), nozzle_temp_min=str(nozzle[0]),
             nozzle_temp_max=str(nozzle[1]), k_value=K_VALUE)
    if slot == EXTERNAL_SLOT:
        a["state"] = 8
    return a


def preset_name(type_, filament_id):
    """The tray's name after a SET: "Generic <type>" for a Bambu generic preset (GF?99, S12/S13/S19/S23), else the
    type (a user preset P..., S5)."""
    fid = str(filament_id or "")
    return f"Generic {type_}".strip() if fid.startswith("GF") and fid.endswith("99") else str(type_)


# The live loaded-untyped tray IS the empty-present tray (S1): no attribute tells them apart.
UNTYPED_TRAY = real_empty_tray(3, exists=True)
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
        self.on_addon_restart = None   # IN-1873: set by Harness; hassio/addon_restart calls it
        self.listeners = []       # (app, callback, entity, attribute, kwargs)
        self.timers = []          # [due, seq, app, callback, kwargs]
        self._seq = 0
        self.alerts = []          # {"service", "title", "message", "t"}
        self.summaries = []       # end-of-print summary pushes
        self.service_calls = []
        # IN-1871: the event bus (listen_event / fire_event), every event fired, and what apps published on the
        # entities a scenario reads back (the bind result sensor).
        self.event_listeners = []   # (app, callback, event, kwargs)
        self.events = []            # {"event", "data", "t", "by"}
        self.published = []         # {"entity_id", "state", "attributes", "t"}
        # IN-1871: AppDaemon's default-namespace state cache is lost (its get_states timed out while HA was
        # starting, live 12-19 14:06). The apps then see no entity: get_state None, entity_exists False, and no
        # state_changed reaches a listener. HA itself keeps working: services still run.
        self.cache_lost = False
        self.printer = None         # FakePrinter, set by the Harness

    # events --------------------------------------------------------------------------------------------
    def fire_event(self, event, by="", **data):
        """HA's event bus: every app listening for `event` gets it now, in registration order."""
        self.events.append({"event": event, "data": dict(data), "t": self.clock.now - EPOCH, "by": by})
        # HA events still reach AppDaemon when its state cache is lost: only the cache is gone
        for app, cb, ev, kw in list(self.event_listeners):
            if ev == event:
                cb(event, dict(data), kw)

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
        if self.cache_lost:
            return    # AppDaemon can't apply a state_changed to a namespace it never loaded: no callback runs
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
        elif service == "bambu_lab/set_filament" and self.printer is not None:
            self.printer.set_filament(**kw)
        elif service == "hassio/addon_restart" and self.on_addon_restart is not None:
            self.on_addon_restart(kw.get("addon"))      # IN-1873: the harness restarts AppDaemon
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
        """AppDaemon stopping an app: its listeners, event listeners and timers go away."""
        self.listeners = [x for x in self.listeners if x[0] is not app]
        self.event_listeners = [x for x in self.event_listeners if x[0] is not app]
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


def slot_of_tray(entity_id):
    for slot in ALL_SLOTS:
        if tray_entity(slot) == entity_id:
            return slot
    return None


class FakePrinter:
    """IN-1871: the P1S side of a tray, as HA's Bambu integration shows it.

    A non-RFID tray has no tag, so the printer can't see which spool is in it: it shows the filament last SET on the
    tray (by Bambu Studio or `bambu_lab.set_filament`), and keeps showing it through a swap (IN-1848). `last_set`
    holds that per slot. `set_filament` lands on the tray `set_delay_s` later, as the printer's MQTT report does."""

    FIELDS = ("type", "color", "filament_id", "name")

    # IN-2072 (S12 -> S13): the first report after a SET reads remain -3, the next one (9 s later) -1.
    SET_DIP_REMAIN = -3
    SET_SETTLE_S = 9.0

    def __init__(self, ha, set_delay_s=3.0):
        self.ha = ha
        self.set_delay_s = float(set_delay_s)
        self.last_set = {}          # slot -> {"type", "color", "filament_id", "name"}
        self.set_calls = []         # {"slot", "fields", "t"}

    @staticmethod
    def holds_spool(attrs):
        """Does the tray hold a spool, so a SET lands on it? `exists` decides when reported (a loaded untyped tray
        reads empty: true with exists: true, and the real printer sets it); without it, not empty."""
        exists = attrs.get("exists")
        return exists if isinstance(exists, bool) else not attrs.get("empty", True)

    def remember(self, slot, attrs):
        self.last_set[slot] = {k: attrs.get(k, "") for k in self.FIELDS}

    def set_filament(self, entity_id=None, **fields):
        slot = slot_of_tray(entity_id)
        if slot is None:
            raise ValueError(f"fake printer: set_filament on unknown entity {entity_id!r}")
        self.set_calls.append({"slot": slot, "fields": dict(fields), "t": self.ha.clock.now - EPOCH})
        color = str(fields.get("tray_color") or "").lstrip("#").upper()
        type_, fid = fields.get("tray_type", ""), fields.get("tray_info_idx", "")
        shown = {"type": type_, "color": f"#{color[:6]}{color[6:8] or 'FF'}", "filament_id": fid,
                 "name": preset_name(type_, fid)}
        ent = tray_entity(slot)

        def land(_kw):
            # IN-2072: the SET wins over whatever the tray read, an RFID tag included (12-28 13:46): ids go to zeros,
            # empty false, attr state 3, tray_weight "0", remain -3 then -1 (S12 -> S13).
            self.last_set[slot] = dict(shown)
            attrs = self.ha.entities.get(ent, {}).get("attributes", {})
            if not self.holds_spool(attrs):
                return
            new = real_typed_tray(slot, type_, shown["name"], shown["color"], fid, remain=self.SET_DIP_REMAIN,
                                  nozzle=(fields.get("nozzle_temp_min", 0), fields.get("nozzle_temp_max", 0)),
                                  exists=attrs.get("exists"))
            new["active"] = bool(attrs.get("active", False))
            self.ha.set(ent, shown["name"], new, replace_attributes=True)
            self.ha.run_in(None, settle, self.SET_SETTLE_S, {})

        def settle(_kw):
            if self.ha.entities.get(ent, {}).get("attributes", {}).get("remain") == self.SET_DIP_REMAIN:
                self.ha.set(ent, None, {"remain": -1})

        self.ha.run_in(None, land, self.set_delay_s, {})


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
            if self._ha.cache_lost:     # IN-1871: AppDaemon's state cache is empty
                return None
            return self._ha.get_state(entity_id, attribute)

        def entity_exists(self, entity_id, namespace=None, **kw):
            if self._ha.cache_lost:
                return False
            return entity_id in self._ha.entities

        def set_state(self, entity_id, state=None, attributes=None, **kw):
            self._ha.published.append({"entity_id": entity_id, "state": state, "attributes": dict(attributes or {}),
                                       "t": self._ha.clock.now - EPOCH})
            self._ha.set(entity_id, state, attributes)

        def listen_state(self, callback, entity=None, attribute=None, **kw):
            self._ha.listeners.append((self, callback, entity, attribute, kw))
            return f"listen_{len(self._ha.listeners)}"

        def listen_event(self, callback, event=None, **kw):
            # IN-1871: events reach the apps (bind/unbind requests, FILAMENT_IQ_SLOT_ASSIGNED, homeassistant_started)
            self._ha.event_listeners.append((self, callback, event, kw))
            return f"event_listener_{len(self._ha.event_listeners)}"

        def fire_event(self, event, **data):
            self._ha.fire_event(event, by=self.name, **data)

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
        self.printer = FakePrinter(self.ha, scenario.get("printer_set_delay_s", 3.0))
        self.ha.printer = self.printer
        self.ha.on_addon_restart = self._addon_restart
        self._requests = 0
        self.world = None           # IN-1871 slice 2: PrintOpsWorld when the scenario sets "print_ops"
        self.bot_replies = []       # what print-ops' bot bind answered, in order
        self.print_cards = []       # print-ops' print card at each print_card event, in order
        self.addon_restarts = []    # IN-1873: hassio/addon_restart calls, in order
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
            ha.set(tray_entity(slot), "Empty", self._empty_tray_attrs(slot))
        if self.reconcile_on or self.sc.get("print_ops"):   # print-ops reads them too (IN-1871)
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
            # IN-1871: the last print ended an hour ago, so a bind/unbind isn't held by the 5 min post-print settle
            ha.entities["input_boolean.filament_iq_print_active"]["last_changed"] = (
                _real_datetime.datetime.fromtimestamp(self.clock.now - 3600, _real_datetime.timezone.utc).isoformat())
        for s in self.sc.get("spools", []):     # IN-1871: spools in Spoolman only (on the shelf, not loaded)
            self._add_spool(s)
        for s in self.sc.get("slots", []):
            self._load_slot(s)

    def _add_spool(self, s):
        material = s.get("material", "PLA")
        color = _hex(s.get("color", "FFFFFF"))
        filament = {"id": int(s.get("filament_db_id", 1000 + zlib.crc32(f"{material}|{color}".encode()) % 1000)),
                    "name": s.get("name", f"Fake {material} {color}"), "material": material,
                    "color_hex": color, "vendor": {"name": "Fake"}}
        if s.get("external_id"):        # IN-1871: Spoolman's filament external_id (live: the Bambu id, GFA00)
            filament["external_id"] = s["external_id"]
        self.spoolman.add(int(s["spool_id"]), float(s.get("spoolman_remaining_g", 800)),
                          float(s.get("initial_g", 1000)), filament, s.get("lot_nr", ""), s.get("location", "Shelf"))

    def _empty_tray_attrs(self, slot, exists=None):
        """IN-2072: an empty tray as HA really shows it (blank ids, type Empty, int numbers). `exists` defaults to
        the scenario's "empty_exists" (false: S3, the slot just emptied; true: S1, which reads like a loaded untyped
        spool)."""
        return real_empty_tray(slot, self.sc.get("empty_exists", False) if exists is None else exists)

    @staticmethod
    def _untyped_tray_attrs(slot=3):
        """A spool is in but no filament is set: the live P1S tray, the same as an empty present tray (S1)."""
        return real_empty_tray(slot, exists=True)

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
        if "lot_nr" in s:              # IN-1871: e.g. "" for an unenrolled spool (the live IN-1848 case)
            lot_nr = s["lot_nr"]
        filament = {"id": int(s.get("filament_db_id", 1000 + zlib.crc32(f"{material}|{color}".encode()) % 1000)),
                    "name": s.get("name", f"Fake {material} {color}"), "material": material,
                    "color_hex": color, "vendor": {"name": "Fake"}}
        if spool_id not in self.spoolman.spools:
            # With reconcile on, a loaded spool is already bound: Spoolman location = the slot's canonical location
            self.spoolman.add(spool_id, remaining, initial, filament, lot_nr,
                              location=SLOT_LOCATION[slot] if self.reconcile_on else "AMS")
        if rfid:
            attrs = real_typed_tray(slot, material, filament["name"], f"#{color}FF", filament_id,
                                    tag_uid=s.get("tag_uid", f"{spool_id:016X}"),
                                    tray_uuid=s.get("tray_uuid") or f"{spool_id:032X}", remain=int(s["remain"]),
                                    tray_weight=f"{tray_weight:g}")
        else:
            attrs = real_typed_tray(slot, material, s.get("tray_name", filament["name"]), f"#{color}FF", filament_id)
            self.printer.remember(slot, attrs)     # the filament set on this tray (Studio / a bind)
        self.ha.set(tray_entity(slot), attrs["name"], attrs, replace_attributes=True)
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
            "data_dir": self.data_dir, "ams_units": AMS_UNITS, "notify_service": "mobile_app_test_phone",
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
                "data_dir": self.data_dir, "notify_service": "mobile_app_test_phone",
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

    # IN-1875: one handler per timeline event (_EVENT_HANDLERS below the methods); _event only dispatches.
    def _event(self, ev):
        kind = ev["event"]
        handler = self._EVENT_HANDLERS.get(kind)
        if handler is None:
            raise ValueError(f"unknown event {kind!r}")
        handler(self, ev)

    @property
    def _status_entity(self):
        return f"sensor.{PREFIX}_print_status"

    def _ev_print_start(self, ev):
        ha = self.ha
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
        ha.set(self._status_entity, "prepare")
        ha.set(self._status_entity, "running")
        self._set_active(ev.get("active_slot"))

    def _ev_active_slot(self, ev):
        self._set_active(ev["slot"])

    def _ev_rfid(self, ev):
        self.ha.set(tray_entity(int(ev["slot"])), attributes={"remain": int(ev["remain"])})

    def _ev_progress(self, ev):
        self.ha.set(f"sensor.{PREFIX}_print_progress", str(ev["pct"]))

    def _ev_runout(self, ev):
        # The AMS reports the tray empty and drops its RFID data (scenario may keep the tag: keep_tag=true),
        # then feeds the continuation tray, if any.
        slot = int(ev["slot"])
        # IN-2072: a run-out reads S3 (Empty, exists false, blank ids, int numbers), ~8 min before the HMS event.
        attrs = real_empty_tray(slot, exists=False)
        attrs["remain"] = 0
        old = self.ha.entities[tray_entity(slot)]["attributes"]
        if ev.get("keep_tag", False):
            attrs.update({k: old.get(k) for k in ("tag_uid", "tray_uuid", "tray_weight")})
        if ev.get("keep_filament_info", False):
            attrs.update({k: old.get(k) for k in ("color", "type", "name")})
        attrs["active"] = bool(old.get("active", False))
        self.ha.set(tray_entity(slot), "Empty", attrs, replace_attributes=True)
        if ev.get("to") is not None:
            self._set_active(None)
            self._set_active(int(ev["to"]))

    def _ev_offline(self, ev):
        self.ha.set(self._status_entity, "unavailable")
        self.ha.set(f"sensor.{PREFIX}_active_tray", "unavailable", {"ams_index": None, "tray_index": None})

    def _ev_online(self, ev):
        self.ha.set(self._status_entity, ev.get("status", "running"))
        if ev.get("active_slot") is not None:
            self._set_active(ev["active_slot"])

    def _ev_print_state(self, ev):      # pause / resume / idle
        self.ha.set(self._status_entity, {"pause": "pause", "resume": "running", "idle": "idle"}[ev["event"]])

    def _ev_end(self, ev):
        self.ha.set(self._status_entity, ev["status"])
        self._set_active(None)

    def _ev_restart(self, ev):
        # IN-1804: AppDaemon restarts. `down_s` seconds pass with no app running (timers due then are lost),
        # then every app is built again from its args and initialize() runs (rehydrate from data_dir + helpers).
        self._stop_apps()
        self.ha.advance_to(self.clock.now + float(ev.get("down_s", 30)))
        self.restarts += 1
        self.ha.cache_lost = False      # IN-1871: a fresh AppDaemon loads HA's states again (live 12-19 14:50)
        self._start_apps()

    def _addon_restart(self, addon):
        # IN-1873: an app called hassio/addon_restart for the AppDaemon add-on. ADDON_RESTART_S later AppDaemon is
        # back: every app is built again. A fresh AppDaemon loads HA's states again, unless the scenario says
        # "addon_restart_heals": false (the self-heal doesn't help, so the cache stays empty).
        self.addon_restarts.append({"t": self.clock.now - EPOCH, "addon": addon})

        def back(_kw):
            self._stop_apps()
            self.restarts += 1
            self.ha.cache_lost = self.ha.cache_lost and not self.sc.get("addon_restart_heals", True)
            self._start_apps()
        self.ha.run_in(None, back, ADDON_RESTART_S, {})

    def _ev_ha_restart(self, ev):
        # IN-1871: HA core restarts. AppDaemon loses the connection, reconnects, and restarts every app
        # ("Processing restart for plugin namespace 'default'"). `set` = helper values HA comes back with.
        # cache_lost: AppDaemon's get_states timed out while HA was starting, so its state cache stays empty
        # (live 12-19 14:06-14:50) until AppDaemon itself restarts.
        self._stop_apps()
        for ent, val in (ev.get("set") or {}).items():
            self.ha.set(ent, val)
        self.ha.advance_to(self.clock.now + float(ev.get("down_s", 60)))
        self.ha.cache_lost = bool(ev.get("cache_lost", False))
        self.restarts += 1
        self._start_apps()
        self.ha.fire_event("homeassistant_started")

    def _ev_printer_integration(self, ev):
        # The printer's HA integration goes away (up: false) or comes back (up: true) while AppDaemon's cache is
        # fine: the print_status sensor disappears from HA, Filament IQ's own helpers stay (gate follow-up, #195).
        ent = self._status_entity
        if ev.get("up", False):
            if getattr(self, "_gone_status", None) is not None:
                self.ha.entities[ent] = self._gone_status
                self._gone_status = None
        else:
            self._gone_status = self.ha.entities.pop(ent, None)

    def _ev_load(self, ev):
        # IN-1871: a non-RFID spool is pushed into the slot. The printer can't see which spool it is: the tray
        # reads loaded with the filament last set on it (IN-1848), unless `shows` gives what it reads instead.
        slot = int(ev["slot"])
        shown = dict(ev.get("shows") or self.printer.last_set.get(slot) or {})
        # IN-2072 (S1 -> S5 / S2): the AMS replays the slot's last preset with zero ids
        attrs = real_typed_tray(slot, shown.get("type", ""), shown.get("name", ""), shown.get("color", "#00000000"),
                                shown.get("filament_id", ""))
        attrs.update(shown)
        self.ha.set(tray_entity(slot), attrs.get("name") or "Unknown", attrs, replace_attributes=True)

    def _ev_bind_request(self, ev):     # bind / unbind
        # IN-1871: what print-ops' slot bind / unbind fires (ui/slot_bind.py): HA event, answer on the result
        # sensor. expected_spool_id defaults to the slot's current helper (what the page showed).
        kind = ev["event"]
        slot = int(ev["slot"])
        self._requests += 1
        payload = {"request_id": ev.get("request_id", f"harness{self._requests}"), "slot": slot,
                   "expected_spool_id": int(ev.get("expected_spool_id", self.ha._spool_id(slot)))}
        if kind == "bind":
            payload["spool_id"] = int(ev["spool_id"])
            if "sync_color_hex" in ev:
                payload["sync_color_hex"] = ev["sync_color_hex"]
        self.ha.fire_event(getattr(_reconcile_mod, "SLOT_BIND_EVENT", "FILAMENT_IQ_BIND_REQUEST") if kind == "bind"
                           else getattr(_reconcile_mod, "SLOT_UNBIND_EVENT", "FILAMENT_IQ_UNBIND_REQUEST"), **payload)

    def _ev_tray(self, ev):
        # IN-1804: set any tray attributes directly (remain, tag_uid, tray_uuid, empty, ...); `state` too.
        # "replace": true drops every other attribute (an unavailable sensor has none).
        attrs = dict(ev.get("attributes") or {})
        self.ha.set(tray_entity(int(ev["slot"])), ev.get("state"), attrs, replace_attributes=bool(ev.get("replace")))

    def _ev_untyped(self, ev):
        # P1 12-31: a spool goes into `slot` (1-7) and no filament is set on it: the tray reads exactly what the live
        # P1S reported (UNTYPED_TRAY), every other attribute dropped.
        slot = int(ev["slot"])
        self.ha.set(tray_entity(slot), UNTYPED_STATE, self._untyped_tray_attrs(slot), replace_attributes=True)

    def _ev_remove(self, ev):
        # IN-1804: the spool is pulled out of the slot. The tray reads Empty with zero tag/uuid and no filament
        # info (what a bare {"id": n} tray report resolves to in ha-bambulab); the active tray is not touched.
        slot = int(ev["slot"])
        self.ha.set(tray_entity(slot), "Empty", self._empty_tray_attrs(slot, exists=False), replace_attributes=True)

    def _ev_bot_bind(self, ev):
        # IN-1871 slice 2: ops-bot asks print-ops to bind (POST /api/bot/slots/N/bind {spool_id}); print-ops runs its
        # checks, fires the event, and waits on the harness clock for Filament IQ's answer. Needs "print_ops": true.
        if self.world is None:
            raise ValueError("bot_bind needs \"print_ops\": true in the scenario")
        reply = self.world.bot_bind(int(ev["slot"]), int(ev["spool_id"]))
        reply["t"] = self.clock.now - EPOCH
        self.bot_replies.append(reply)

    def _ev_bot_unbind(self, ev):
        # IN-1871 seed 2 (IN-1869): ops-bot asks print-ops to unbind the slot (POST /api/bot/slots/N/unbind
        # {expected_spool_id}). Its reply goes in bot_replies with the bind replies, in order. Needs "print_ops": true.
        if self.world is None:
            raise ValueError("bot_unbind needs \"print_ops\": true in the scenario")
        reply = self.world.bot_unbind(int(ev["slot"]), int(ev["expected_spool_id"]))
        reply["t"] = self.clock.now - EPOCH
        self.bot_replies.append(reply)

    def _ev_ops_bot_say(self, ev):
        # IN-1869 part 2: Jerry types `say` to ops-bot; ops-bot's real code talks to print-ops' real handlers. Its
        # reply goes in bot_replies with the others ({state: ok/refused/..., why: the reply text}). Needs
        # "print_ops": true and "ops_bot": true (HARNESS_OPS_BOT).
        if self.world is None:
            raise ValueError("ops_bot_say needs \"print_ops\": true in the scenario")
        reply = self.world.ops_bot_say(str(ev["say"]))
        reply["t"] = self.clock.now - EPOCH
        self.bot_replies.append(reply)

    def _ev_printer_error(self, ev):
        # IN-1871 seed 4: the printer's error sensor (binary_sensor.<prefix>_print_error) with ha-bambulab's numbered
        # attributes ("1-Error", "1-Code", ...). "lines": the error texts; "on": false clears it.
        on = ev.get("on", True)
        attrs = {}
        for i, line in enumerate(ev.get("lines", []), 1):
            attrs[f"{i}-Error"] = line
        # replace, not merge: like ha-bambulab, the sensor carries only the current errors (a cleared or shorter error
        # must not keep old N-Error text)
        self.ha.set(f"binary_sensor.{PREFIX}_print_error", "on" if on else "off", attrs, replace_attributes=True)

    def _ev_print_card(self, ev):
        # IN-1871 seed 4: read print-ops' print card (GET /api/printer's card). Needs "print_ops": true.
        if self.world is None:
            raise ValueError("print_card needs \"print_ops\": true in the scenario")
        card = self.world.print_card()
        self.print_cards.append({"t": self.clock.now - EPOCH, "state": card.get("state"),
                                 "problem": card.get("problem")})

    _EVENT_HANDLERS = {
        "print_start": _ev_print_start, "active_slot": _ev_active_slot, "rfid": _ev_rfid, "progress": _ev_progress,
        "runout": _ev_runout, "offline": _ev_offline, "online": _ev_online, "pause": _ev_print_state,
        "resume": _ev_print_state, "idle": _ev_print_state, "end": _ev_end, "restart": _ev_restart,
        "ha_restart": _ev_ha_restart, "load": _ev_load, "bind": _ev_bind_request, "unbind": _ev_bind_request,
        "tray": _ev_tray, "untyped": _ev_untyped, "remove": _ev_remove, "bot_bind": _ev_bot_bind, "bot_unbind": _ev_bot_unbind, "printer_error": _ev_printer_error, "print_card": _ev_print_card,
        "ops_bot_say": _ev_ops_bot_say,
        "printer_integration": _ev_printer_integration,
    }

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
        if self.sc.get("print_ops"):       # IN-1871 slice 2: the real print-ops in the same world
            import printops_world
            self.ha.set(f"binary_sensor.{PREFIX}_online", "on")
            self.world = printops_world.PrintOpsWorld(self, monkeypatch, self.tmp)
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
        # IN-1871: what the slot looks like after everything (helpers, tray), every bind/unbind answer, the logs
        helpers = {}
        for slot in ALL_SLOTS:
            helpers[slot] = {k[len(f"input_text.ams_slot_{slot}_"):]: v["state"] for k, v in self.ha.entities.items()
                             if k.startswith(f"input_text.ams_slot_{slot}_")}
        trays = {slot: dict(self.ha.entities[tray_entity(slot)]["attributes"]) for slot in ALL_SLOTS}
        bind_entity = getattr(_reconcile_mod, "SLOT_BIND_RESULT_ENTITY", "sensor.filament_iq_slot_bind_result")
        bind_results = [dict(p["attributes"], outcome=p["state"]) for p in self.ha.published
                        if p["entity_id"] == bind_entity]
        status = (self.ha.entities.get("input_text.filament_iq_reconciler_status") or {}).get("state")
        return {"charged": charged, "per_print": per_print, "methods": methods, "spools": spools,
                "alerts": list(self.ha.alerts), "writes": list(self.spoolman.writes),
                "owed": owed, "disagree": sorted(int(k) for k in ledger),
                "helpers": helpers, "trays": trays, "bind_results": bind_results, "reconciler_status": status,
                "set_filament": list(self.printer.set_calls), "logs": self.all_logs(),
                "service_calls": list(self.ha.service_calls), "addon_restarts": list(self.addon_restarts),
                "bot_replies": list(self.bot_replies), "print_cards": list(self.print_cards)}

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


# IN-1875: one function per expectation key. Each takes (exp, res, tol) and returns its mismatch lines; check()
# runs them in this order (the order the mismatches were always listed in).

def _check_charged(exp, res, tol):
    bad = []
    for sid, want in (exp.get("charged") or {}).items():
        got = res["charged"].get(int(sid), 0.0)
        if abs(got - float(want)) > tol:
            bad.append(f"spool {sid}: charged {got:.2f} g, expected {float(want):.2f} g (±{tol:g})")
    if exp.get("charged") is not None:
        for sid, got in res["charged"].items():
            if str(sid) not in exp["charged"] and abs(got) > tol:
                bad.append(f"spool {sid}: charged {got:.2f} g, expected nothing")
    return bad


def _check_per_print(exp, res, tol):
    bad = []
    for label, want_map in (exp.get("per_print") or {}).items():
        got_map = res["per_print"].get(label, {})
        for sid, want in want_map.items():
            got = got_map.get(int(sid), 0.0)
            if abs(got - float(want)) > tol:
                bad.append(f"print {label} spool {sid}: charged {got:.2f} g, expected {float(want):.2f} g (±{tol:g})")
    return bad


def _check_remaining(exp, res, tol):
    bad = []
    for sid, want in (exp.get("remaining_g") or {}).items():
        got = res["spools"][int(sid)]["remaining_g"]
        if abs(got - float(want)) > tol:
            bad.append(f"spool {sid}: remaining {got:.2f} g after, expected {float(want):.2f} g (±{tol:g})")
    return bad


def _check_emptied(exp, res, tol):
    bad = []
    for sid in exp.get("emptied", []):
        s = res["spools"][int(sid)]
        if s["remaining_g"] > tol or s["location"] != "Empty":
            bad.append(f"spool {sid}: expected zeroed and location Empty, got {s['remaining_g']:.2f} g, "
                       f"location {s['location']}")
    for sid in exp.get("not_emptied", []):
        s = res["spools"][int(sid)]
        if s["location"] == "Empty" or s["archived"]:
            bad.append(f"spool {sid}: marked Empty/archived but it did not run out")
    return bad


def _check_methods(exp, res, tol):
    bad = []
    for sid, want in (exp.get("methods") or {}).items():
        got = res["methods"].get(int(sid), [])
        if want not in got:
            bad.append(f"spool {sid}: method {got or 'none'}, expected {want}")
    return bad


def _check_location(exp, res, tol):
    bad = []
    for sid, want in (exp.get("location") or {}).items():
        got = res["spools"][int(sid)]["location"]
        if got != want:
            bad.append(f"spool {sid}: location {got!r} after, expected {want!r}")
    return bad


def _check_no_write(exp, res, tol):
    bad = []
    for sid, kinds in (exp.get("no_write") or {}).items():
        for w in forbidden_writes(res["writes"], int(sid), kinds):
            bad.append(f"spool {sid}: forbidden write at t={w['t']:.0f} (print {w['print']}, app {w.get('app') or '?'}):"
                       f" {describe_write(w)}")
    return bad


def _check_ledger(exp, res, tol):
    bad = []
    for sid, want in (exp.get("owed") or {}).items():
        got = res.get("owed", {}).get(int(sid), 0.0)
        if abs(got - float(want)) > tol:
            bad.append(f"spool {sid}: owed {got:.2f} g in the Disagree ledger, expected {float(want):.2f} g (±{tol:g})")
    if exp.get("disagree") is not None:
        got, want = res.get("disagree", []), sorted(int(x) for x in exp["disagree"])
        if got != want:
            bad.append(f"open Disagree records {got}, expected {want}")
    return bad


def _check_helpers(exp, res, tol):          # IN-1871: {"4": {"spool_id": "130", "status": "OK"}}
    bad = []
    for slot, want in (exp.get("helpers") or {}).items():
        got = res["helpers"].get(int(slot), {})
        for k, v in want.items():
            if str(got.get(k)) != str(v):
                bad.append(f"slot {slot}: helper {k} = {got.get(k)!r} after, expected {v!r}")
    return bad


def _check_tray(exp, res, tol):             # IN-1871: {"4": {"color": "#D02020FF"}}
    bad = []
    for slot, want in (exp.get("tray") or {}).items():
        got = res["trays"].get(int(slot), {})
        for k, v in want.items():
            if str(got.get(k, "")).upper() != str(v).upper():
                bad.append(f"slot {slot}: tray {k} = {got.get(k)!r} after, expected {v!r}")
    return bad


def _check_bind_results(exp, res, tol):     # IN-1871: [{"action": "bind", "outcome": "ok"}, ...]
    bad = []
    if exp.get("bind_results") is None:
        return bad
    got = res["bind_results"]
    want = exp["bind_results"]
    if len(got) != len(want):
        bad.append(f"{len(got)} bind/unbind answer(s), expected {len(want)}: "
                   + "; ".join(f"{r.get('action')} {r.get('outcome')} ({r.get('why')})" for r in got))
    for i, (g, w) in enumerate(zip(got, want)):
        for k, v in w.items():
            if str(g.get(k)) != str(v):
                bad.append(f"answer {i + 1} ({g.get('action')}): {k} = {g.get(k)!r}, expected {v!r}"
                           + (f" (why: {g.get('why')})" if g.get("why") else ""))
    return bad


def _check_logs(exp, res, tol):             # IN-1871: regexes over every app log line
    bad = []
    for pat in exp.get("logs_absent", []):
        hits = [f"t={t:.0f} {n}: {m}" for t, n, _, m in res["logs"] if re.search(pat, m)]
        if hits:
            bad.append(f"log line matching {pat!r} (must not happen): {hits[0]}" + (f" (+{len(hits) - 1})"
                                                                                 if len(hits) > 1 else ""))
    for pat in exp.get("logs_present", []):
        if not any(re.search(pat, m) for _, _, _, m in res["logs"]):
            bad.append(f"no log line matching {pat!r}")
    return bad


def _check_reconciler_status(exp, res, tol):
    bad = []
    if exp.get("reconciler_status_not") is not None:
        st = str(res.get("reconciler_status") or "")
        for word in exp["reconciler_status_not"]:
            if word.lower() in st.lower():
                bad.append(f"reconciler status {st!r} after, must not read {word!r}")
    return bad


def _check_alerts(exp, res, tol):
    bad = []
    allowed = [a.lower() for a in exp.get("alerts", [])]
    optional = [a.lower() for a in exp.get("alerts_allowed", [])]    # may be sent, not required
    for a in res["alerts"]:
        if not any(x in (a["title"] + " " + a["message"]).lower() for x in allowed + optional):
            bad.append(f"unexpected alert at t={a['t']:.0f}: {a['service']} {a['title']!r}")
    for want in allowed:
        if not any(want in (a["title"] + " " + a["message"]).lower() for a in res["alerts"]):
            bad.append(f"expected an alert matching {want!r}, none sent")
    return bad


def _check_bot_replies(exp, res, tol):      # IN-1871 slice 2: [{"state": "refused", "why_has": "filament id"}]
    bad = []
    if exp.get("bot_replies") is None:
        return bad
    got, want = res.get("bot_replies", []), exp["bot_replies"]
    if len(got) != len(want):
        bad.append(f"{len(got)} bot repl(ies), expected {len(want)}: "
                   + "; ".join(f"{r.get('state')} ({r.get('why')})" for r in got))
    for i, (g, w) in enumerate(zip(got, want)):
        for k, v in w.items():
            if k == "why_has":
                if str(v).lower() not in str(g.get("why") or "").lower():
                    bad.append(f"bot reply {i + 1}: why {g.get('why')!r} does not say {v!r}")
            elif str(g.get(k)) != str(v):
                bad.append(f"bot reply {i + 1}: {k} = {g.get(k)!r}, expected {v!r} (why: {g.get('why')!r})")
    return bad


def _check_print_cards(exp, res, tol):
    # IN-1871 seed 4: [{"kind": "info", "headline": "...", "lines_have": "...", "not_headline": "..."}] or
    # [{"problem": null}]: the card's problem object at each print_card event, in order.
    bad = []
    if exp.get("print_cards") is None:
        return bad
    got, want = res.get("print_cards", []), exp["print_cards"]
    if len(got) != len(want):
        bad.append(f"{len(got)} print card read(s), expected {len(want)}")
    for i, (g, w) in enumerate(zip(got, want)):
        prob = g.get("problem")
        where = f"print card {i + 1} (t={g.get('t')})"
        if "problem" in w and w["problem"] is None:
            if prob is not None:
                bad.append(f"{where}: problem {prob!r}, expected none")
            continue
        if not isinstance(prob, dict):
            bad.append(f"{where}: no problem shown (card state {g.get('state')!r}), expected {w!r}")
            continue
        for k, v in w.items():
            if k == "lines_have":
                text = " ".join(str(x) for x in prob.get("lines") or [])
                if str(v).lower() not in text.lower():
                    bad.append(f"{where}: lines {prob.get('lines')!r} do not say {v!r}")
            elif k == "not_headline":
                if str(v).lower() in str(prob.get("headline") or "").lower():
                    bad.append(f"{where}: headline {prob.get('headline')!r} (must not say {v!r})")
            elif str(prob.get(k)) != str(v):
                bad.append(f"{where}: {k} = {prob.get(k)!r}, expected {v!r} (headline {prob.get('headline')!r})")
    return bad


def _check_counts(exp, res, tol):
    # IN-1873: exact counts. push_counts {"appdaemon": 1}: pushes (any alert but the bell's
    # persistent_notification/create, which one notification also sends) whose title + message contain the text;
    # service_counts {"hassio/addon_restart": 1}: service calls by name.
    bad = []
    for text, n in (exp.get("push_counts") or {}).items():
        got = sum(1 for a in res["alerts"] if not a["service"].startswith("persistent_notification/")
                  and text.lower() in (a["title"] + " " + a["message"]).lower())
        if got != n:
            bad.append(f"{got} push(es) matching {text!r}, expected {n}")
    for svc, n in (exp.get("service_counts") or {}).items():
        got = sum(1 for c in res.get("service_calls", []) if c["service"] == svc)
        if got != n:
            bad.append(f"{got} call(s) of {svc}, expected {n}")
    return bad


CHECKS = (_check_charged, _check_per_print, _check_remaining, _check_emptied, _check_methods, _check_location,
          _check_no_write, _check_ledger, _check_helpers, _check_tray, _check_bind_results, _check_logs,
          _check_reconciler_status, _check_counts, _check_bot_replies, _check_print_cards, _check_alerts)


def check(scenario, res):
    """Compare a result to the scenario's `expect` block. Returns a list of human-readable mismatches."""
    exp = scenario["expect"]
    tol = float(exp.get("tolerance_g", 1.0))
    bad = []
    for fn in CHECKS:
        bad += fn(exp, res, tol)
    return bad
