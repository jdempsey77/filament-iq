"""
FilamentIQ Base — shared config validation and entity prefix construction.

All FilamentIQ AppDaemon apps inherit from FilamentIQBase.
Entity naming: sensor.{prefix}_{sensor_name} where prefix = printer_model + printer_serial (lowercased).
ha-bambulab tray entities: sensor.{prefix}_ams_{ams_entity_idx}_tray_{tray_idx}
  - AMS Pro (4 trays): ams_entity_idx=1, tray_idx=1..4
  - AMS HT: ams_entity_idx=128, 129, or 130, tray_idx=1
active_tray sensor uses ams_index 0 for first AMS, 128/129/130 for HT.
"""

import json
import os
import time

import hassapi as hass

TERMINAL_PRINT_STATES = frozenset({
    "finish", "finished", "completed",
    "failed", "error",
    "cancelled", "canceled",
})


def _default_ams_units():
    """Default AMS layout: AMS Pro (slots 1-4) + HT (slots 5-7)."""
    return [
        {"type": "ams_2_pro", "ams_index": 0, "slots": [1, 2, 3, 4]},
        {"type": "ams_ht", "ams_index": 128, "slots": [5]},
        {"type": "ams_ht", "ams_index": 129, "slots": [6]},
        {"type": "ams_ht", "ams_index": 130, "slots": [7]},
    ]


def build_slot_mappings(prefix: str, ams_units=None):
    """Build TRAY_ENTITY_BY_SLOT, SLOT_BY_TRAY_ENTITY, AMS_TRAY_TO_SLOT, CANONICAL_LOCATION_BY_SLOT.

    ams_units: list of {type, ams_index, slots}. Default: AMS Pro + HT.
    Returns: (tray_entity_by_slot, slot_by_tray_entity, ams_tray_to_slot, canonical_location_by_slot)
    """
    if ams_units is None:
        ams_units = _default_ams_units()

    tray_entity_by_slot = {}
    ams_tray_to_slot = {}
    canonical_location_by_slot = {}

    for unit in ams_units:
        ams_index = int(unit.get("ams_index", 0))
        slots = unit.get("slots", [])
        unit_type = str(unit.get("type", "ams_2_pro"))

        if unit_type == "external":
            # External spool: dedicated ha-bambulab entity, not an AMS tray.
            # active_ams_index=255, active_tray_index=0 per ha-bambulab source.
            for slot in slots:
                slot = int(slot)
                entity_id = f"sensor.{prefix}_externalspool_external_spool"
                tray_entity_by_slot[slot] = entity_id
                ams_tray_to_slot[(255, 0)] = slot
                canonical_location_by_slot[slot] = "External"
            continue  # skip AMS tray loop

        # ha-bambulab: ams_1 for first unit (ams_index 0), ams_128/129 for HT
        ams_entity_idx = 1 if ams_index == 0 else ams_index

        for i, slot in enumerate(slots):
            slot = int(slot)
            tray_idx = i + 1  # 1-based in entity
            entity_id = f"sensor.{prefix}_ams_{ams_entity_idx}_tray_{tray_idx}"
            tray_entity_by_slot[slot] = entity_id
            ams_tray_to_slot[(ams_index, i)] = slot  # tray_index 0-based for active_tray
            # CANONICAL: AMS1_Slot1, AMS128_Slot1, AMS129_Slot1, AMS130_Slot1
            loc_ams = 1 if ams_index == 0 else ams_index
            canonical_location_by_slot[slot] = f"AMS{loc_ams}_Slot{tray_idx}"

    slot_by_tray_entity = {v: k for k, v in tray_entity_by_slot.items()}
    return tray_entity_by_slot, slot_by_tray_entity, ams_tray_to_slot, canonical_location_by_slot


class FilamentIQBase(hass.Hass):
    """Base class for FilamentIQ apps. Provides config validation and entity prefix building."""

    FIQ_ENABLED_ENTITY = "input_boolean.filament_iq_enabled"
    FIQ_DEFAULT_DATA_DIR = "/addon_configs/a0d7b954_appdaemon/data/filament_iq"
    FIQ_REGISTRY_MAX_ENTRIES = 200

    def __init_subclass__(cls, **kwargs):
        """Wrap each concrete app's initialize() so the notification registry
        loads, self-heals (dismiss-all if already paused), and the pause
        listener registers automatically — no per-app wiring required.

        First, an app that reads printer state waits for HA's state
        (_fiq_ha_state_ready, IN-1697): if the printer's print_status entity
        is not in AppDaemon's state yet, nothing is wired and initialize()
        is tried again later.

        Two hard guarantees, verified by tests:
        - Once that state is there, the subclass's own initialize() always
          runs, no matter what _fiq_bootstrap() does (even an exception
          escaping every internal try/except there is still caught here).
        - A sentinel on the wrapper (_fiq_is_wrapped) makes wrapping
          idempotent, so a partial module reload that re-triggers
          __init_subclass__ on an already-wrapped method cannot stack a
          second bootstrap call onto every initialize().
        """
        super().__init_subclass__(**kwargs)
        orig_initialize = cls.__dict__.get("initialize")
        if orig_initialize is not None and not getattr(orig_initialize, "_fiq_is_wrapped", False):
            def _fiq_wrapped_initialize(self):
                # AppDaemon introspects initialize()'s signature before
                # calling it and rejects anything other than (self) — no
                # *args/**kwargs passthrough here, and it is always called
                # with zero arguments in practice.
                if not self._fiq_ha_state_ready():
                    return None
                try:
                    self._fiq_bootstrap()
                except Exception as exc:
                    try:
                        self.log(f"FIQ_BOOTSTRAP_UNEXPECTED_FAILURE error={exc}", level="WARNING")
                    except Exception:
                        pass
                return orig_initialize(self)
            _fiq_wrapped_initialize._fiq_is_wrapped = True
            cls.initialize = _fiq_wrapped_initialize

    # IN-1697: after an HA restart AppDaemon can start the apps on an empty state cache (its get_states request
    # timed out while HA was still starting). An app that reads printer state waits for it instead of wiring blind.
    FIQ_HA_STATE_RETRY_S = 30
    FIQ_HA_STATE_LOG_EVERY = 10  # attempts between log lines while still waiting (5 min at 30 s)
    # IN-1873: the cache only reloads when AppDaemon restarts. One app per AppDaemon (FIQ_HA_STATE_HEALER, set by
    # AmsRfidReconcile) restarts the AppDaemon add-on once after FIQ_HA_STATE_HEAL_AFTER_S of waiting, and pushes
    # Jerry only if the state is still missing FIQ_HA_STATE_PUSH_AFTER_S after that. A marker file in the data dir
    # (it survives the restart) allows one self-heal and one push; only the state loading clears it (no expiry), so
    # however long the cache stays broken the restart never loops. A cache that holds FIQ_STATUS_ENTITY (Filament
    # IQ's own helper) did load: the printer's integration is down instead, and a restart can't help (gate, #195).
    FIQ_HA_STATE_HEALER = False
    FIQ_HA_STATE_HEAL_AFTER_S = 600
    FIQ_HA_STATE_PUSH_AFTER_S = 600
    FIQ_APPDAEMON_ADDON_SLUG = "a0d7b954_appdaemon"
    FIQ_HA_STATE_MARK = "ha_state_self_heal.json"
    FIQ_STATUS_ENTITY = "input_text.filament_iq_reconciler_status"

    def _fiq_ha_state_entity(self):
        """The entity whose presence shows HA's state is loaded, or None for an app that reads no printer state."""
        if not str(self.args.get("printer_serial", "") or "").strip():
            return None
        return f"sensor.{self._build_entity_prefix()}_print_status"

    def _fiq_ha_state_ready(self) -> bool:
        """True when the app may start. Otherwise log, schedule another try of initialize(), and return False."""
        entity = self._fiq_ha_state_entity()
        try:
            ready = entity is None or self.entity_exists(entity)
            why = "not found"
        except Exception as exc:  # an AppDaemon whose check raises on a None state cache: not ready, retry anyway
            ready, why = False, f"check failed ({type(exc).__name__}: {exc})"
        if ready:
            self._fiq_note_ha_state_ready()
            return True
        self._fiq_wait_for_ha_state(entity, why)
        return False

    def _fiq_note_ha_state_ready(self) -> None:
        attempts = getattr(self, "_fiq_ha_state_attempts", 0)
        if attempts:
            self.log(f"HA_STATE_READY after {attempts} attempt(s) — initialising", level="INFO")
        self._fiq_ha_state_attempts = 0
        self._fiq_heal_skip_logged = False
        if self.FIQ_HA_STATE_HEALER:
            mark = self._fiq_heal_mark_read()
            if mark:
                self.log(f"HA_STATE_SELF_HEAL_WORKED state loaded after the AppDaemon restart "
                         f"(pushed={bool(mark.get('pushed'))})", level="WARNING")
            self._fiq_heal_mark_clear()

    def _fiq_wait_for_ha_state(self, entity, why="not found") -> None:
        attempts = getattr(self, "_fiq_ha_state_attempts", 0) + 1
        self._fiq_ha_state_attempts = attempts
        retry_s = self.FIQ_HA_STATE_RETRY_S
        if attempts == 1:
            self.log(f"HA_STATE_NOT_READY {entity} {why} — retrying in {retry_s}s", level="WARNING")
        elif attempts % self.FIQ_HA_STATE_LOG_EVERY == 0:
            self.log(
                f"HA_STATE_NOT_READY {entity} still {why} after {attempts} attempts "
                f"(~{(attempts - 1) * retry_s}s) — retrying in {retry_s}s. If HA is up, AppDaemon's state "
                f"cache did not load (get_states timed out): restart the AppDaemon add-on",
                level="ERROR",
            )
        if self.FIQ_HA_STATE_HEALER:
            try:
                self._fiq_ha_state_heal(entity, (attempts - 1) * retry_s)
            except Exception as exc:  # the heal must never stop the retry
                self.log(f"HA_STATE_SELF_HEAL_FAILED {type(exc).__name__}: {exc}", level="WARNING")
        self.run_in(self._fiq_retry_initialize, retry_s)

    # IN-1873 self-heal ---------------------------------------------------------------------------------
    def _fiq_heal_mark_path(self) -> str:
        return os.path.join(self.fiq_data_dir(), self.FIQ_HA_STATE_MARK)

    def _fiq_now_ts(self) -> float:
        """Epoch seconds for the self-heal marker and its restart-to-push gap (IN-1890). Not AppDaemon's naive local
        datetime(), whose timestamp jumps an hour at a DST change: a push 5 minutes after the restart, or an hour
        late."""
        return time.time()

    def _fiq_heal_mark_read(self) -> dict:
        """The marker of a self-heal not yet cleared by the state loading, or {}."""
        try:
            with open(self._fiq_heal_mark_path()) as fh:
                mark = json.load(fh)
        except (OSError, ValueError):
            return {}
        healed_at = mark.get("healed_at") if isinstance(mark, dict) else None
        if not isinstance(healed_at, (int, float)):
            return {}
        return mark

    def _fiq_heal_mark_write(self, mark: dict) -> None:
        path = self._fiq_heal_mark_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(mark, fh)
        os.replace(tmp, path)

    def _fiq_heal_mark_clear(self) -> None:
        try:
            os.remove(self._fiq_heal_mark_path())
        except FileNotFoundError:
            pass
        except OSError as exc:
            self.log(f"HA_STATE_SELF_HEAL_MARK_CLEAR_FAILED {exc}", level="WARNING")

    def _fiq_heal_status(self, text: str) -> None:
        """reconciler_status through a service call: services still work while the state cache is empty."""
        try:
            self.call_service("input_text/set_value", entity_id=self.FIQ_STATUS_ENTITY,
                              value=f"{text} · {self.datetime().strftime('%H:%M')}")
        except Exception as exc:
            self.log(f"HA_STATE_SELF_HEAL_STATUS_FAILED {exc}", level="WARNING")

    def _fiq_cache_loaded(self) -> bool:
        """True when AppDaemon's cache holds Filament IQ's own helper, so it did load. A check that raises counts as
        not loaded, as in _fiq_ha_state_ready."""
        try:
            return bool(self.entity_exists(self.FIQ_STATUS_ENTITY))
        except Exception:
            return False

    def _fiq_ha_state_heal(self, entity, waited_s: float) -> None:
        """After FIQ_HA_STATE_HEAL_AFTER_S of waiting: restart the AppDaemon add-on once; if the state is still
        missing FIQ_HA_STATE_PUSH_AFTER_S after that, one push to Jerry. Runs mid-print too: the apps are blind."""
        if waited_s < self.FIQ_HA_STATE_HEAL_AFTER_S:
            return
        if self._fiq_cache_loaded():
            if not getattr(self, "_fiq_heal_skip_logged", False):
                self._fiq_heal_skip_logged = True
                self.log(f"HA_STATE_SELF_HEAL_SKIPPED {entity} not found for ~{int(waited_s)}s, but AppDaemon's cache "
                         f"has {self.FIQ_STATUS_ENTITY}: the printer's integration is down, not AppDaemon; "
                         f"waiting without a restart", level="WARNING")
            return
        now = self._fiq_now_ts()
        mark = self._fiq_heal_mark_read()
        slug = str(self.args.get("appdaemon_addon_slug", self.FIQ_APPDAEMON_ADDON_SLUG) or "").strip()
        if not mark:
            self._fiq_heal_mark_write({"healed_at": now, "pushed": False})
            self._fiq_heal_status("AppDaemon state missing · restarting AppDaemon")
            self.log(f"HA_STATE_SELF_HEAL {entity} not found for ~{int(waited_s)}s: AppDaemon's state cache did not "
                     f"load; restarting the AppDaemon add-on ({slug}) once", level="ERROR")
            self.call_service("hassio/addon_restart", addon=slug)
            return
        if mark.get("pushed") or now - mark["healed_at"] < self.FIQ_HA_STATE_PUSH_AFTER_S:
            return
        mark["pushed"] = True
        self._fiq_heal_mark_write(mark)
        self._fiq_heal_status("AppDaemon state missing · restart the AppDaemon add-on")
        self.log(f"HA_STATE_SELF_HEAL_DID_NOT_WORK {entity} still not found after the AppDaemon restart: "
                 f"pushing once", level="ERROR")
        self.fiq_notify(
            "Filament IQ: AppDaemon has no Home Assistant state",
            "Filament IQ can't see the printer: AppDaemon's copy of Home Assistant's state didn't load after a "
            "restart, and an automatic AppDaemon restart didn't fix it. Restart the AppDaemon add-on "
            "(Settings > Add-ons > AppDaemon > Restart). Slots and usage aren't tracked until then.",
            notification_id="filament_iq_appdaemon_state", push=True,
            push_service=str(self.args.get("notify_service", "") or "").strip() or None,
            tag="filament_iq_appdaemon_state")

    def _fiq_retry_initialize(self, kwargs) -> None:
        self.initialize()

    def _fiq_bootstrap(self) -> None:
        """Run once, right before an app's own initialize() logic. Every
        failure here is caught and logged — a registry/listener problem must
        never block an app from starting (fail open, always)."""
        try:
            self._fiq_load_registry()
        except Exception as exc:
            self.log(f"FIQ_BOOTSTRAP_REGISTRY_LOAD_FAILED error={exc}", level="WARNING")
            self._fiq_registry = []
        try:
            if not self.fiq_enabled():
                self.fiq_dismiss_all()
        except Exception as exc:
            self.log(f"FIQ_BOOTSTRAP_DISMISS_FAILED error={exc}", level="WARNING")
        try:
            entity = str(self.args.get("enabled_entity", self.FIQ_ENABLED_ENTITY))
            self.listen_state(self._fiq_on_pause_state_change, entity)
        except Exception as exc:
            self.log(f"FIQ_BOOTSTRAP_LISTENER_FAILED error={exc}", level="WARNING")

    def _fiq_on_pause_state_change(self, entity, attribute, old, new, kwargs) -> None:
        """Fires on every state change of the switch entity. Only acts on a
        transition TO off — resuming (-> on) never replays or re-creates
        anything. Idempotent: off->off, a restart while already off, and a
        double-fire are all harmless because fiq_dismiss_all() just re-clears
        an already-empty (or already-consistent) registry.
        """
        if new != "off":
            return
        try:
            self.fiq_dismiss_all()
        except Exception as exc:
            self.log(f"FIQ_PAUSE_DISMISS_FAILED error={exc}", level="WARNING")

    def fiq_data_dir(self) -> str:
        """The app's data dir: args data_dir, else FIQ_DEFAULT_DATA_DIR (the AppDaemon add-on's own data folder)."""
        data_dir = str(self.args.get("data_dir", "") or "").strip().rstrip("/")
        return data_dir or self.FIQ_DEFAULT_DATA_DIR

    def _fiq_registry_path(self) -> str:
        name = str(getattr(self, "name", "") or "app")
        return os.path.join(self.fiq_data_dir(), f"active_notifications_{name}.json")

    def _fiq_ensure_registry_loaded(self) -> None:
        if getattr(self, "_fiq_registry", None) is None:
            self._fiq_load_registry()

    def _fiq_load_registry(self) -> None:
        """Load this app's on-disk notification registry. Never raises: a
        missing file is an empty registry, a corrupt one logs a warning and
        starts empty."""
        self._fiq_registry = []
        path = self._fiq_registry_path()
        try:
            with open(path, "r") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except Exception as exc:
            self.log(f"FIQ_REGISTRY_CORRUPT path={path} error={exc}", level="WARNING")
            return
        if isinstance(data, list):
            self._fiq_registry = [str(x) for x in data]
        else:
            self.log(f"FIQ_REGISTRY_CORRUPT path={path} error=not_a_list", level="WARNING")

    def _fiq_save_registry(self) -> None:
        path = self._fiq_registry_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp_path = f"{path}.tmp"
            with open(tmp_path, "w") as f:
                json.dump(self._fiq_registry, f)
            os.replace(tmp_path, path)
        except Exception as exc:
            self.log(f"FIQ_REGISTRY_SAVE_FAILED path={path} error={exc}", level="WARNING")

    def _fiq_registry_add(self, notification_id) -> None:
        self._fiq_ensure_registry_loaded()
        nid = str(notification_id)
        if nid in self._fiq_registry:
            self._fiq_registry.remove(nid)
        self._fiq_registry.append(nid)
        if len(self._fiq_registry) > self.FIQ_REGISTRY_MAX_ENTRIES:
            self._fiq_registry = self._fiq_registry[-self.FIQ_REGISTRY_MAX_ENTRIES:]
        self._fiq_save_registry()

    def fiq_dismiss(self, notification_id) -> None:
        """Dismiss a persistent notification and remove it from the registry.
        Ungated — dismissal must work while paused."""
        nid = str(notification_id)
        try:
            self.call_service("persistent_notification/dismiss", notification_id=nid)
        except Exception as exc:
            self.log(f"FIQ_DISMISS_FAILED notification_id={nid} error={exc}", level="WARNING")
        self._fiq_ensure_registry_loaded()
        if nid in self._fiq_registry:
            self._fiq_registry.remove(nid)
            self._fiq_save_registry()

    def fiq_dismiss_all(self) -> None:
        """Dismiss every notification this app instance has registered, then
        truncate the registry. The registry is authoritative — never iterate
        HA's persistent-notification list and delete by prefix/wildcard,
        that would destroy unrelated HA notices."""
        self._fiq_ensure_registry_loaded()
        for nid in list(self._fiq_registry):
            try:
                self.call_service("persistent_notification/dismiss", notification_id=nid)
            except Exception as exc:
                self.log(f"FIQ_DISMISS_ALL_ITEM_FAILED notification_id={nid} error={exc}", level="WARNING")
        self._fiq_registry = []
        self._fiq_save_registry()

    def fiq_enabled(self) -> bool:
        """Read the master pause switch. Fail open: missing/unknown/unavailable/errors -> True.

        Warns once per app instance (not per call) so a typo'd entity name
        never silently floods the log while still never silently pausing
        the system.
        """
        entity = str(self.args.get("enabled_entity", self.FIQ_ENABLED_ENTITY))
        try:
            state = self.get_state(entity)
        except Exception as exc:
            self._fiq_enabled_warn_once(
                f"FIQ_ENABLED_READ_FAILED entity={entity} error={exc}"
            )
            return True
        if state in (None, "", "unknown", "unavailable"):
            self._fiq_enabled_warn_once(
                f"FIQ_ENABLED_UNRESOLVED entity={entity} state={state!r}"
            )
            return True
        return str(state) == "on"

    def _fiq_enabled_warn_once(self, msg: str) -> None:
        if getattr(self, "_fiq_enabled_warned", False):
            return
        self._fiq_enabled_warned = True
        self.log(msg, level="WARNING")

    # Notification standard: pushes go through HA's script.notify_jerry so the
    # payload shape (tag/group/url/interruption level, iOS thread-id) lives in one place.
    FIQ_NOTIFY_GROUP = "filament-iq"
    FIQ_TAP_URL = "/lovelace-stage/printer"
    # The docs' stand-in for a real notifier name (this repo is public): never a service to call (IN-2056).
    FIQ_NOTIFY_PLACEHOLDER = "mobile_app_YOUR_DEVICE"
    _FIQ_HELPER_RECIPIENTS = {
        "jerry_mobile": "jerry", "notify.jerry_mobile": "jerry",
        "household_mobile": "household", "notify.household_mobile": "household",
    }

    def fiq_notify(self, title, message, notification_id=None, push=False,
                    push_service=None, tag=None, url=None, level="active") -> bool:
        """Single notification chokepoint: gates persistent + push notifications
        on the master pause switch. When paused, logs one debug line and sends
        nothing.

        Pushes to jerry_mobile / household_mobile go through script.notify_jerry
        (tag replaces a prior push for the same subject; url is the tap target).
        Any other configured service keeps the legacy direct notify/<service>
        call so recipients never change. `notification_id` creates the bell
        entry as before; bell-only callers (push=False) are untouched.

        IN-2056: it never raises. No service set (or the docs' placeholder)
        means no push and one warning per app; a bell or a push HA refuses
        (a notify service it doesn't have) is one warning line. On 12-29 a
        ServiceException from here ended a tray-set callback before it
        reconciled its slot, and its traceback failed every HA deploy's ready
        check until AppDaemon restarted.

        Returns True only when everything it was asked to send went out (the
        bell when notification_id is given, the push when push=True). Paused,
        no service, or refused: False, so a caller that records "pushed" can
        try again later.
        """
        sent = True
        if not self.fiq_enabled():
            self.log(f"FIQ_PAUSED suppressed notification: {title}", level="DEBUG")
            return False
        if notification_id is not None:
            try:
                self.call_service(
                    "persistent_notification/create",
                    title=title,
                    message=message,
                    notification_id=notification_id,
                )
                self._fiq_registry_add(notification_id)
            except Exception as exc:
                sent = False
                self.log(f"FIQ_NOTIFY_BELL_FAILED notification_id={notification_id} "
                         f"error={type(exc).__name__}: {str(exc)[:200]}", level="WARNING")
        if not push:
            return sent
        service = str(push_service or getattr(self, "notify_service", None) or "").strip()
        if not service or service == self.FIQ_NOTIFY_PLACEHOLDER:
            if not getattr(self, "_fiq_no_service_warned", False):
                self._fiq_no_service_warned = True
                self.log(f"FIQ_NOTIFY_NO_SERVICE no push sent ({title}): set notify_service for this app "
                         f"in apps.yaml", level="WARNING")
            return False
        recipients = self._FIQ_HELPER_RECIPIENTS.get(service)
        try:
            if recipients:
                self.call_service(
                    "script/notify_jerry",
                    title=title,
                    message=message,
                    tag=tag or notification_id or "filament-iq",
                    group=self.FIQ_NOTIFY_GROUP,
                    url=url or str(self.args.get("tap_url", self.FIQ_TAP_URL)),
                    level=level,
                    recipients=recipients,
                )
            else:
                self.call_service(f"notify/{service}", title=title, message=message)
        except Exception as exc:
            self.log(f"FIQ_NOTIFY_PUSH_FAILED service={service} error={type(exc).__name__}: {str(exc)[:200]}",
                     level="WARNING")
            return False
        return sent

    @property
    def dry_run(self) -> bool:
        """True when explicitly configured dry_run, OR the master switch is paused."""
        return bool(getattr(self, "_dry_run_cfg", False)) or not self.fiq_enabled()

    @dry_run.setter
    def dry_run(self, value) -> None:
        self._dry_run_cfg = bool(value)

    def fiq_write_blocked(self, what: str, target: str, detail=None) -> bool:
        """Spoolman write chokepoint gate. Reuses dry_run (config OR paused
        switch) rather than adding a second mechanism. Call at the top of every
        method that issues a non-GET Spoolman request: if this returns True,
        log WOULD_<what> and return None without touching the network.
        """
        if not self.dry_run:
            return False
        self.log(
            f"WOULD_{what} target={target} detail={detail!r} "
            f"(dry_run/paused — Spoolman write suppressed)",
            level="INFO",
        )
        return True

    def _validate_config(self, required_keys: list, typed_keys: dict = None,
                         range_keys: dict = None) -> None:
        """Validate config: presence, type, and range.

        required_keys: list of key names that must be present and truthy.
        typed_keys: {key: (type_cls, default)} — validate type if key present.
            For bool: value must be actual bool (not string "yes" or int 1).
            For int/float: value is cast via type_cls(); ValueError on failure.
        range_keys: {key: (min_val, max_val)} — validate range after type check.
            None = no bound on that side.
        """
        errors = []

        # Phase 1: required keys (presence check)
        missing = [k for k in required_keys if not self.args.get(k)]
        if missing:
            for key in missing:
                msg = f"Required config key '{key}' is missing"
                self.log(f"CONFIG_ERROR {msg}", level="ERROR")
                errors.append(msg)

        # Phase 2: type validation
        if typed_keys:
            for key, (type_cls, default) in typed_keys.items():
                raw = self.args.get(key)
                if raw is None:
                    continue  # optional key absent, will use default
                if type_cls is bool:
                    if not isinstance(raw, bool):
                        msg = (f"Config key '{key}' must be bool, "
                               f"got {type(raw).__name__}: {raw!r}")
                        self.log(f"CONFIG_ERROR {msg}", level="ERROR")
                        errors.append(msg)
                else:
                    try:
                        type_cls(raw)
                    except (ValueError, TypeError):
                        msg = (f"Config key '{key}' must be {type_cls.__name__}, "
                               f"got {type(raw).__name__}: {raw!r}")
                        self.log(f"CONFIG_ERROR {msg}", level="ERROR")
                        errors.append(msg)

        # Phase 3: range validation
        if range_keys:
            for key, (min_val, max_val) in range_keys.items():
                raw = self.args.get(key)
                if raw is None:
                    continue
                try:
                    val = float(raw)
                except (ValueError, TypeError):
                    continue  # type error already caught above
                if min_val is not None and val < min_val:
                    msg = (f"Config key '{key}' must be >= {min_val}, "
                           f"got {val}")
                    self.log(f"CONFIG_ERROR {msg}", level="ERROR")
                    errors.append(msg)
                if max_val is not None and val > max_val:
                    msg = (f"Config key '{key}' must be <= {max_val}, "
                           f"got {val}")
                    self.log(f"CONFIG_ERROR {msg}", level="ERROR")
                    errors.append(msg)

        if errors:
            raise ValueError(
                f"FilamentIQ config errors: {'; '.join(errors)}"
            )

        self.log("CONFIG_VALID", level="INFO")

    def _check_spoolman_connectivity(self) -> None:
        """Check if Spoolman is reachable. WARNING on failure (non-blocking)."""
        url = str(self.args.get("spoolman_url", "")).rstrip("/")
        if not url:
            return
        import urllib.request
        try:
            req = urllib.request.Request(f"{url}/api/v1/info", method="GET")
            urllib.request.urlopen(req, timeout=5)
            self.log(f"SPOOLMAN_REACHABLE url={url}", level="INFO")
        except Exception as exc:
            self.log(
                f"SPOOLMAN_UNREACHABLE url={url} error={exc}",
                level="WARNING",
            )

    def _build_entity_prefix(self) -> str:
        """Construct entity prefix from printer_model + printer_serial (lowercased).

        Example: printer_model='p1s', printer_serial='YOUR_PRINTER_SERIAL'
        → prefix = 'p1s_your_printer_serial'

        Entity names follow: sensor.{prefix}_{sensor_name}
        """
        model = str(self.args.get("printer_model", "p1s")).strip().lower()
        serial = str(self.args.get("printer_serial", "")).strip().lower()
        if not serial:
            return model
        return f"{model}_{serial}"

    def _build_slot_mappings(self):
        """Build slot mappings from self.args['ams_units']. Returns (tray_entity_by_slot, slot_by_tray_entity, ams_tray_to_slot, canonical_location_by_slot)."""
        prefix = self._build_entity_prefix()
        ams_units = self.args.get("ams_units")
        return build_slot_mappings(prefix, ams_units)

    def _get_all_slots(self) -> list:
        """Return sorted list of slot numbers from ams_units config."""
        tray_entity_by_slot, _, _, _ = self._build_slot_mappings()
        return sorted(tray_entity_by_slot.keys())
