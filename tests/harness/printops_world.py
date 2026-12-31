"""IN-1871 slice 2: print-ops in the harness world.

The REAL print-ops code (its ui/ modules, from a print-ops checkout) runs in-process against the harness's fake HA and
fake Spoolman, on the harness clock. Only the edges are fake:

- HTTP: `requests.sessions.Session.request` is patched, so every `requests.get/post/patch` print-ops makes (and
  slot_bind's captured http_post/http_get) lands on HA's REST face here (`/api/states`, `/api/states/<id>`,
  `/api/events/<event>`, `/api/services/<domain>/<service>`, bearer token checked) or on the FakeSpoolman.
- Time: print-ops' sleeps advance the harness clock (so Filament IQ's timers run while print-ops waits for an answer,
  as they would live); its monotonic clocks and "now" read the harness clock.
- Config: env (HA URL, token, entity prefix, data dir, bot key file, kill switches) set before the import;
  `printer.HA_URL` and `spoolman.SPOOLMAN_URL` are pointed at the fakes.

Where print-ops comes from: HARNESS_PRINT_OPS = a print-ops checkout (or an exported tree) that has ui/. Unset, the
scenarios that need print-ops are skipped. Needs print-ops' runtime deps (requests, fastapi) in the interpreter.

Fake data only: 192.0.2.x URLs, a key built at runtime.
"""

from __future__ import annotations

import json as _json
import io
import os
import secrets
import sys
import types
import urllib.error
import urllib.parse
import urllib.request

import fiq_harness as fh

ENV = "HARNESS_PRINT_OPS"
HA_URL = "http://192.0.2.2:8123"
PEER = "127.0.0.1"
# print-ops' ui modules the bind path uses; imported once per process from HARNESS_PRINT_OPS/ui
MODULES = ("printer", "binding", "printcard", "control", "print_dryrun", "start_login", "slot_bind", "bot_auth",
           "bot_bind", "spoolman")


def ui_dir():
    root = os.environ.get(ENV, "").strip()
    if not root:
        return None
    ui = os.path.join(os.path.abspath(root), "ui")
    return ui if os.path.isfile(os.path.join(ui, "bot_bind.py")) else None


def available():
    if ui_dir() is None:
        return False
    try:
        import requests  # noqa: F401
        import fastapi  # noqa: F401
    except ImportError:
        return False
    return True


_MODS = None
OPS_BOT_ENV = "HARNESS_OPS_BOT"    # an ops-bot checkout or exported tree with opsbot/ (IN-1869 part 2)
_BOT = None


def _load_ops_bot():
    """ops-bot's service, http, writes and config, imported once per process; None without HARNESS_OPS_BOT."""
    global _BOT
    if _BOT is not None:
        return _BOT
    root = os.environ.get(OPS_BOT_ENV, "").strip()
    if not root or not os.path.isfile(os.path.join(root, "opsbot", "service.py")):
        return None
    root = os.path.abspath(root)
    if root not in sys.path:
        sys.path.insert(0, root)
    import importlib
    service, http, writes, config = (importlib.import_module(f"opsbot.{m}")
                                     for m in ("service", "http", "writes", "config"))
    _BOT = types.SimpleNamespace(handle=service.handle, HttpError=http.HttpError, writes=writes,
                                 Settings=config.Settings)
    return _BOT
_TOKEN = "harness-" + secrets.token_hex(8)    # built at runtime: never a literal token in the repo


def _world_env(tmpdir) -> dict:
    """The env print-ops runs with in the harness. Fake values only (192.0.2.x, a token built at runtime)."""
    return {"HOME_ASSISTANT_URL": HA_URL, "HOME_ASSISTANT_TOKEN": _TOKEN, "PRINTER_ENTITY_PREFIX": fh.PREFIX,
            "PRINT_OPS_DATA_DIR": os.path.join(str(tmpdir), "print-ops-data")}


def _load(tmpdir):
    """Import print-ops' ui modules (once per process). Some modules read the env at import, so it is set for the
    import only and put back after (IN-1878): each test sets it again through monkeypatch (PrintOpsWorld._patch),
    so nothing leaks into later tests."""
    global _MODS
    if _MODS is not None:
        return _MODS
    ui = ui_dir()
    env = _world_env(tmpdir)
    before = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        if ui not in sys.path:
            sys.path.insert(0, ui)
        import importlib
        _MODS = types.SimpleNamespace(**{m: importlib.import_module(m) for m in MODULES})
    finally:
        for k, v in before.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return _MODS


class _FakeTimeMod(types.ModuleType):
    """`time` for a print-ops module: sleep advances the harness clock; time/monotonic read it."""

    def __init__(self, world):
        super().__init__("time")
        self._w = world

    def sleep(self, s):
        self._w.sleep(s)

    def time(self):
        return self._w.h.clock.now

    def monotonic(self):
        return self._w.h.clock.now

    # IN-1878: the wall-clock readers read the harness clock too, never the real one
    def localtime(self, secs=None):
        import time as _t
        return _t.localtime(self.time() if secs is None else secs)

    def gmtime(self, secs=None):
        import time as _t
        return _t.gmtime(self.time() if secs is None else secs)

    def strftime(self, fmt, t=None):
        import time as _t
        return _t.strftime(fmt, self.localtime() if t is None else t)

    def ctime(self, secs=None):
        import time as _t
        return _t.ctime(self.time() if secs is None else secs)

    def __getattr__(self, name):
        import time as _t
        return getattr(_t, name)


class PrintOpsWorld:
    def __init__(self, harness, monkeypatch, tmpdir):
        self.h = harness
        self.mp = monkeypatch
        self.tmp = str(tmpdir)
        self.calls = []            # every HTTP call print-ops made: {"method", "url", "status", "t"}
        self.m = _load(tmpdir)
        self._patch()

    # edges -------------------------------------------------------------------------------------------------------
    def _patch(self):
        import requests
        m, mp = self.m, self.mp
        data = os.path.join(self.tmp, "print-ops-data")
        os.makedirs(data, exist_ok=True)
        key = "k-" + secrets.token_hex(32)      # print-ops wants >= 48 characters, file mode 0600 (bot_auth)
        key_file = os.path.join(self.tmp, "bot.key")
        with open(key_file, "w") as fh_:
            fh_.write(key + "\n")
        os.chmod(key_file, 0o600)
        self.bot_key = key
        for k, v in dict(_world_env(self.tmp), PRINT_OPS_DATA_DIR=data).items():   # per test (IN-1878)
            mp.setenv(k, v)
        mp.setenv("PRINT_OPS_BOT_KEY_FILE", key_file)
        mp.setenv("PRINT_OPS_SLOT_BIND_ENABLED", "1")
        mp.setenv("PRINT_OPS_BOT_BIND_ENABLED", "1")
        mp.setenv("PRINT_OPS_BOT_UNBIND_ENABLED", "1")   # IN-1869 part 1 (bot unbind, runner #2334)
        mp.setattr(m.printer, "HA_URL", HA_URL)
        mp.setattr(m.spoolman, "SPOOLMAN_URL", fh.SPOOLMAN_URL)
        if hasattr(m.control, "DATA_DIR"):
            from pathlib import Path
            mp.setattr(m.control, "DATA_DIR", Path(data))
        mp.setattr(requests.sessions.Session, "request", self._session_request)
        ftime = _FakeTimeMod(self)
        for name in ("printer", "binding", "bot_bind", "slot_bind", "print_dryrun", "control"):
            mod = getattr(m, name)
            if getattr(mod, "time", None) is not None and isinstance(getattr(mod, "time"), types.ModuleType):
                mp.setattr(mod, "time", ftime)
        mp.setattr(m.slot_bind, "clock", ftime.monotonic)
        mp.setattr(m.slot_bind, "sleep", ftime.sleep)
        dt = fh._datetime_module(self.h.clock).datetime
        for name in ("printcard", "printer", "slot_bind", "binding", "control", "bot_bind"):   # bot_bind: P1 12-31
            mod = getattr(m, name)
            if getattr(mod, "datetime", None) is _real_datetime_class():
                mp.setattr(mod, "datetime", dt)
        # caches are per process: start every scenario cold
        m.printer.clear_cache()
        m.binding.clear_cache()
        if hasattr(m.printer, "reset_serial"):
            m.printer.reset_serial()

    def sleep(self, s):
        self.h.ha.advance_to(self.h.clock.now + float(s))

    # HTTP --------------------------------------------------------------------------------------------------------
    def _session_request(self, method, url, params=None, data=None, headers=None, json=None, **kw):
        # set on the Session class as a bound method of this world: requests calls it as session.request(method=, url=)
        method = method.upper()
        body = json
        if body is None and data:
            try:
                body = _json.loads(data if isinstance(data, str) else data.decode())
            except (ValueError, AttributeError):
                body = None
        if url.startswith(HA_URL):
            status, payload = self._ha(method, url[len(HA_URL):], body, headers or {})
        elif url.startswith(fh.SPOOLMAN_URL):
            status, payload = self._spoolman(method, url, params, body)
        else:
            raise AssertionError(f"print-ops called an address outside the harness: {method} {url}")
        self.calls.append({"method": method, "url": url, "status": status, "t": self.h.clock.now - fh.EPOCH})
        return _response(url, status, payload)

    def _ha(self, method, path, body, headers):
        ha = self.h.ha
        auth = {k.lower(): v for k, v in headers.items()}.get("authorization", "")
        if auth != f"Bearer {_TOKEN}":
            return 401, {"message": "401: Unauthorized"}
        path = path.split("?")[0]
        if method == "GET" and path == "/api/states":
            return 200, [ha.get_state(e, "all") for e in sorted(ha.entities)]
        if method == "GET" and path.startswith("/api/states/"):
            row = ha.get_state(path[len("/api/states/"):], "all")
            return (200, row) if row is not None else (404, {"message": "Entity not found."})
        if method == "POST" and path.startswith("/api/events/"):
            event = path[len("/api/events/"):]
            ha.fire_event(event, by="print-ops", **(body or {}))
            return 200, {"message": f"Event {event} fired."}
        if method == "POST" and path.startswith("/api/services/"):
            domain, service = path[len("/api/services/"):].split("/", 1)
            ha.call_service(f"{domain}/{service}", **(body or {}))
            return 200, []
        return 404, {"message": f"fake HA: no route {method} {path}"}

    def _spoolman(self, method, url, params, body):
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, data=_json.dumps(body).encode() if body is not None else None, method=method)
        try:
            with self.h.spoolman.urlopen(req) as r:
                return r.status, _json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, {"message": "not found"}

    # what a scenario drives --------------------------------------------------------------------------------------
    def bot_bind(self, slot, spool_id):
        """ops-bot's POST /api/bot/slots/{slot}/bind {spool_id}, as server.py hands it to bot_bind.handle."""
        raw = _json.dumps({"spool_id": spool_id}).encode()
        headers = {"host": self.m.bot_auth.LOOPBACK_HOST, self.m.bot_auth.KEY_HEADER: self.bot_key,
                   "content-type": "application/json", "content-length": str(len(raw))}
        code, body = self.m.bot_bind.handle(headers, PEER, str(slot), raw)
        return {"code": code, **body}

    def bot_unbind(self, slot, expected_spool_id):
        """ops-bot's POST /api/bot/slots/{slot}/unbind {expected_spool_id} (IN-1869), as server.py would hand it to
        bot_bind.handle_unbind (same headers and peer as bot_bind). print-ops without it answers state "missing",
        so a scenario that needs it fails on its checks (FAIL in prove.sh), not with a crash (ERROR)."""
        fn = getattr(self.m.bot_bind, "handle_unbind", None)
        if fn is None:
            return {"code": 404, "ok": False, "state": "missing", "slot": slot,
                    "why": "print-ops has no bot unbind (bot_bind.handle_unbind, IN-1869)"}
        raw = _json.dumps({"expected_spool_id": expected_spool_id}).encode()
        headers = {"host": self.m.bot_auth.LOOPBACK_HOST, self.m.bot_auth.KEY_HEADER: self.bot_key,
                   "content-type": "application/json", "content-length": str(len(raw))}
        code, body = fn(headers, PEER, str(slot), raw)
        return {"code": code, **body}

    def ops_bot_say(self, sentence):
        """IN-1869 part 2: Jerry types `sentence` to ops-bot. ops-bot's real code (HARNESS_OPS_BOT = an ops-bot tree
        with opsbot/) runs, and its HTTP calls to print-ops go to print-ops' real handlers, as server.py hands them
        over: GET /api/bot/slots/options -> bot_options.handle, POST .../bind -> bot_bind.handle, POST .../unbind ->
        bot_bind.handle_unbind. A non-2xx answer reaches ops-bot as its HttpError, as over HTTP."""
        bot = _load_ops_bot()
        if bot is None:
            return {"code": 0, "state": "missing", "why": f"no ops-bot tree with opsbot/ in {OPS_BOT_ENV}"}
        import importlib
        options = importlib.import_module("bot_options")
        base = "http://print-ops.invalid/print-shop"

        def fetch(method, url, body=None, timeout=5, headers=None):
            if not url.startswith(base + "/api/bot/slots/"):
                raise bot.HttpError(404, "")       # the model and anything else: not part of this world
            raw = _json.dumps(body).encode() if body is not None else b""
            hdrs = {"host": self.m.bot_auth.LOOPBACK_HOST, "content-type": "application/json",
                    "content-length": str(len(raw)), **{k.lower(): v for k, v in (headers or {}).items()}}
            rest = url[len(base + "/api/bot/slots/"):]
            if method == "GET" and rest == "options":
                code, out = options.handle(hdrs, PEER)
            elif method == "POST" and rest.endswith("/unbind"):
                code, out = self.m.bot_bind.handle_unbind(hdrs, PEER, rest[:-len("/unbind")], raw)
            elif method == "POST" and rest.endswith("/bind"):
                code, out = self.m.bot_bind.handle(hdrs, PEER, rest[:-len("/bind")], raw)
            else:
                raise bot.HttpError(404, "")
            if code >= 300:
                raise bot.HttpError(code, _json.dumps(out))
            return out

        bot.writes.reset_limit()
        settings = bot.Settings(print_url=base, model_url="http://model.invalid")
        out = bot.handle(sentence, settings, fetch, io.StringIO(), key_reader=lambda: self.bot_key,
                         clock=lambda: self.h.clock.now)
        return {"code": 200, "state": out.get("status"), "why": out.get("reply"), "action": out.get("action")}

    def print_card(self):
        """The Printer tab's print card, as GET /api/printer builds it: printer.fetch_states() through the fake HA,
        then printer.build_printer (no Spoolman spools, an empty control log, now = the harness clock)."""
        p = self.m.printer
        p.clear_cache()
        states = p.fetch_states()
        out = p.build_printer(states, None, now=_real_datetime_class().fromtimestamp(self.h.clock.now, _utc()),
                              log_entries=[])
        return out.get("card") or {}


def _utc():
    import datetime
    return datetime.timezone.utc


def _real_datetime_class():
    import datetime
    return datetime.datetime


def _response(url, status, payload):
    import requests
    r = requests.models.Response()
    r.status_code = status
    r._content = _json.dumps(payload).encode()
    r.headers["Content-Type"] = "application/json"
    r.url = url
    r.encoding = "utf-8"
    r.reason = {200: "OK", 401: "Unauthorized", 404: "Not Found"}.get(status, "")
    return r
