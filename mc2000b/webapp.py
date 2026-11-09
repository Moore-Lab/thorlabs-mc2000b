"""MC2000B control page: the web surface for the Thorlabs MC2000B optical chopper.

A FastAPI app that drives one chopper through :class:`mc2000b.Chopper` and
serves the browser page that operates it. This is the standalone control
surface; the xsphere-daq panel mounts the same app under ``/chopper``, as it
mounts the Rigol generator under ``/rigol``.

Run it standalone::

    python -m mc2000b.webapp --com sim --port 8040
    python -m mc2000b.webapp --com auto
    python -m mc2000b.webapp --com COM9

then open http://127.0.0.1:8040/. ``--com auto`` (the default) takes the one
MC2000B on USB, found by its USB product string without opening any port;
``sim`` drives mc2000b.sim and needs no hardware.

Mount it from the panel::

    from mc2000b import Chopper
    from mc2000b import webapp as chopper_web
    chopper = Chopper("auto")                     # opens nothing yet
    app.mount("/chopper", chopper_web.create_app(chopper, manage_lifecycle=False,
                                                 reference=ch2_hook))
    # and in the panel's own lifespan: chopper.connect() ... chopper.close()

``manage_lifecycle=False`` omits the startup/shutdown lifespan, because
Starlette does not run a mounted sub-app's lifespan: the panel connects and
closes the chopper from its own, so one place brings the rig up and down.
Closing does not stop the blade: the chopper holds its own lock. (The xsphere-daq
panel stops it on its own shutdown, before the close; standalone, Ctrl+C leaves
it as it is.)

``reference`` is the parent's hook onto whatever drives EXT REF IN (on the rig,
Rigol DG822 CH2), duck-typed::

    reference.label                  "Rigol DG822 CH2"
    reference.state()                {"available", "on", "frequency", "error", "note"}
    reference.set(frequency=, on=)   the same dict; ChopperError or ValueError on refusal

Standalone there is none, and /api/reference answers 404, which is what tells
the page to leave its external-reference panel out.

HTTP API, all JSON::

    GET  /                       the page (Cache-Control: no-cache)
    GET  /static/{fname}         its assets
    GET  /api/state              STATE (mc2000b.controller.STATE_KEYS)
    GET  /api/devices            {"devices": [...find_choppers(), sim], "reason"}
    GET  /api/blades             every blade the firmware knows, for the blade picker
    POST /api/connect            {port?}: from disconnected     -> STATE
    POST /api/disconnect                                       -> STATE
    POST /api/start              {wait_lock?: s}               -> STATE
    POST /api/stop                                             -> STATE
    POST /api/nudge              {seconds?}  pulse a STOPPED blade to a new
                                 position. NOT an angle -- firmware 4.16 has no
                                 position command; see Controller.nudge
    POST /api/settings           {frequency, phase, reference, output, nharmonic,
                                  dharmonic, intensity, oncycle, restart?} -> STATE
    POST /api/blade              {blade: index | model, confirm: true}     -> STATE
    GET  /api/reference          reference.state() plus its label | 404
    POST /api/reference          {frequency?, on?}             -> the same

Every POST is JSON (``Content-Type: application/json``, ``{}`` when there is
nothing to say) from this app's own origin: nothing here is authenticated, and
a form or a no-cors fetch from another page in the browser would otherwise
start the blade (_cross_site). ``port`` is "auto", "sim", the one the app was
started with, or a port find_choppers() lists.

Errors are ``{"detail": "..."}`` written for the operator: 403 a request from
another origin, 404 a thing that is not there, 409 a request the chopper's
state refuses (a standby-only setting while the blade spins, a connect to
another port while connected), 415 a POST that is not JSON, 422 a value it
cannot take, 503 not connected, a lost link or a timeout. Never a 500 with a traceback: the Chopper's lifecycle never
raises, every action's failure is mapped below, and a catch-all turns anything
that slips through into a readable 503.

The path operations are plain ``def`` on purpose: FastAPI runs them in worker
threads, so a start that waits for the lock, or a read that sits on the serial
timeout, blocks one worker instead of the event loop. The Chopper serialises
its own access to the port.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
from contextlib import asynccontextmanager
from typing import Optional, Tuple
from urllib.parse import urlsplit

from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from .blades import BLADES
from .controller import (NUDGE_DEFAULT_S, NUDGE_MAX_S, NUDGE_MIN_S, Chopper,
                         port_spec)
from .errors import ChopperError, CommandError, NotAllowed, NotInStandby
from .sim import SIM_DEVICE

log = logging.getLogger(__name__)

_STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

SETTING_KEYS = ("frequency", "phase", "reference", "output", "nharmonic", "dharmonic",
                "intensity", "oncycle")

# A start that waits for the lock holds a worker thread for the whole wait. The
# blade locks in seconds; anything much longer is a mistake that would pin
# threads the rest of the panel needs.
MAX_WAIT_LOCK_S = 30.0


def _status_of(exc: BaseException) -> int:
    # NotInStandby is the line between 409 (stop the blade, or ask for a
    # restart) and 422 (fix the value).
    if isinstance(exc, NotInStandby):
        return 409
    if isinstance(exc, NotAllowed):
        return 422
    if isinstance(exc, CommandError):
        # The driver checks every value first, so this is the firmware refusing
        # one the driver let through: still the value's fault, not the link's.
        return 422
    if isinstance(exc, (ValueError, TypeError)):
        return 422
    return 503


def _detail(exc: BaseException) -> str:
    return str(exc) if isinstance(exc, (ChopperError, ValueError)) else \
        f"{type(exc).__name__}: {exc}"


def _call(fn, *args, **kwargs):
    """One action, its failures mapped onto the HTTP contract."""
    try:
        return fn(*args, **kwargs)
    except HTTPException:
        raise
    except Exception as exc:
        status = _status_of(exc)
        if status == 503 and not isinstance(exc, ChopperError):
            log.exception("chopper page: unexpected failure")
        raise HTTPException(status, _detail(exc))


def _cross_site(request) -> Optional[Tuple[int, str]]:
    """``(status, detail)`` refusing a POST another web page could have sent, else None.

    Nothing here is authenticated, so any page open in a browser that can reach
    the panel could otherwise start the blade: a form posted to /api/start, or
    a fetch() in "no-cors" mode, goes out with no preflight. Requiring a JSON
    body closes that (a browser preflights a cross-origin JSON POST, and this
    app answers no preflight), and Sec-Fetch-Site and Origin, where the browser
    sends them, are checked as well. Scripts and the page itself pass: they post
    JSON from the same origin.
    """
    kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if kind != "application/json":
        return 415, ("the chopper's API takes JSON only (Content-Type: application/json, even "
                     "for an empty body): a form or text POST is how another web page in the "
                     "browser could start the blade")
    site = request.headers.get("sec-fetch-site", "").lower()
    if site and site not in ("same-origin", "none"):
        return 403, f"refused a {site} request: only this page may change the chopper"
    origin = request.headers.get("origin")
    if origin is not None:
        host = request.headers.get("host", "")
        if urlsplit(origin).netloc.lower() != host.lower():
            return 403, (f"refused a request from {origin}: only a page served from {host} may "
                         f"change the chopper")
    return None


def _body(payload) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(422, f"the request body must be a JSON object, not "
                                 f"{type(payload).__name__}")
    return payload


def _flag(payload: dict, key: str, default: bool = False) -> bool:
    value = payload.get(key, default)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise HTTPException(422, f"{key!r} must be true or false, not {value!r}")
    return value


def _number(payload: dict, key: str) -> Optional[float]:
    value = payload.get(key)
    if value is None:
        return None
    # bool is an int in Python: without this, {"wait_lock": true} would wait 1 s.
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise HTTPException(422, f"{key!r} must be a number, not {value!r}")
    try:
        number = float(value)
    except ValueError:
        raise HTTPException(422, f"{key!r} must be a number, not {value!r}") from None
    if not math.isfinite(number):
        raise HTTPException(422, f"{key!r} must be a finite number, not {value!r}")
    return number


def _devices() -> dict:
    reason = ""
    found = []
    try:
        from .ports import find_choppers
        found = [dict(d) for d in find_choppers()]
    except Exception as exc:
        reason = f"could not look for choppers on USB ({_detail(exc)})"
    if not found and not reason:
        reason = "no MC2000B found on USB (is it plugged in and switched on?)"
    return {"devices": found + [dict(SIM_DEVICE)], "reason": reason}


def _blades() -> dict:
    return {"blades": [
        {"index": b.index, "model": b.model, "kind": b.kind, "duty": b.duty, "note": b.note,
         "rings": {t.name: {"slots": t.slots, "range": [t.f_min, t.f_max]} for t in b.tracks}}
        for b in BLADES.values()]}


def create_app(chopper: Chopper, *, manage_lifecycle: bool = True, reference=None) -> FastAPI:
    """Build the FastAPI app for one :class:`mc2000b.Chopper`.

    ``manage_lifecycle=False`` omits the lifespan so a parent app owns connect
    and close: Starlette does not run a mounted sub-app's lifespan, so True
    while mounted would leave the chopper unopened. ``reference`` is the hook
    onto the source driving EXT REF IN (see the module docstring), or None.
    """
    @asynccontextmanager
    async def lifespan(app):
        chopper.connect()
        try:
            yield
        finally:
            chopper.close()

    app = (FastAPI(lifespan=lifespan, title="Thorlabs MC2000B") if manage_lifecycle
           else FastAPI(title="Thorlabs MC2000B"))
    app.state.chopper = chopper
    app.state.reference = reference
    app.state.shutdown_hooks = [chopper.close]
    # What the chopper was built for, which /api/connect may always name.
    configured = chopper.spec

    @app.middleware("http")
    async def _same_origin_json(request, call_next):    # noqa: ANN001 - starlette signature
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            refusal = _cross_site(request)
            if refusal is not None:
                return JSONResponse(status_code=refusal[0], content={"detail": refusal[1]})
        return await call_next(request)

    @app.exception_handler(Exception)
    async def _never_500(request, exc):       # noqa: ANN001 - starlette signature
        # Reaching this is a bug in a path below; the operator still gets a line
        # instead of a traceback page, and Starlette re-raises for the log.
        return JSONResponse(status_code=503, content={"detail": _detail(exc)})

    # --- page -----------------------------------------------------------------
    # Edited constantly and read from disk per request: a browser holding a
    # stale chopper.js would silently undo a fix (the dock's and Rigol's policy).
    def _page(fname: str) -> FileResponse:
        return FileResponse(os.path.join(_STATIC, fname), headers={"Cache-Control": "no-cache"})

    @app.get("/")
    def index():
        if not os.path.isfile(os.path.join(_STATIC, "index.html")):
            return HTMLResponse(
                "<!doctype html><meta charset='utf-8'>"
                "<body style=\"margin:0;background:#111;color:#ddd;"
                "font-family:system-ui,sans-serif;padding:24px\">"
                "<h2 style='color:#c77'>MC2000B page assets are missing</h2>"
                "<pre style='white-space:pre-wrap;color:#bbb'>mc2000b/static/index.html "
                "not found in the thorlabs-mc2000b repository</pre>"
                "<p style='color:#888'>The HTTP API under /api is unaffected.</p>"
                "</body>", status_code=503)
        return _page("index.html")

    @app.get("/static/{fname}")
    def static_file(fname: str):
        # basename() is the traversal guard; no StaticFiles mount, so the
        # no-cache header above always applies.
        base = os.path.basename(fname)
        if not base or not os.path.isfile(os.path.join(_STATIC, base)):
            raise HTTPException(404, f"no asset {base!r}")
        return _page(base)

    # --- the chopper ------------------------------------------------------------
    def connected_state(st: dict) -> dict:
        if not st["connected"]:
            raise HTTPException(503, st["error"] or "the chopper is not connected")
        return st

    @app.get("/api/state")
    def get_state():
        return chopper.state()

    @app.get("/api/devices")
    def get_devices():
        return _devices()

    @app.get("/api/blades")
    def get_blades():
        return _blades()

    def check_port(spec: str) -> None:
        """Refuse a port the page may not switch to.

        Not while connected elsewhere: switching drops a working link first, and
        the page would lose the chopper for a typo. And only "auto", "sim", the
        port the chopper was set up with, or a port find_choppers() lists: the
        connect probes whatever answers, and a port that is not an MC2000B by
        its USB descriptor may be another instrument.
        """
        if chopper.connected and spec not in (chopper.spec, port_spec(chopper.port)):
            raise HTTPException(409, f"connected to {chopper.port}: disconnect first to switch "
                                     f"to {spec}")
        if spec in ("auto", "sim", configured):
            return
        listed = {port_spec(str(d.get("port"))) for d in _devices()["devices"]}
        if spec not in listed:
            raise HTTPException(422, f"{spec} is not an MC2000B on USB (by its USB descriptor): "
                                     f"choose one of {', '.join(sorted(listed))}")

    @app.post("/api/connect")
    def post_connect(payload=Body(default_factory=dict)):
        payload = _body(payload)
        port = payload.get("port")
        if port is not None and not isinstance(port, str):
            raise HTTPException(422, f"'port' must be text such as \"COM9\", \"auto\" or "
                                     f"\"sim\", not {port!r}")
        if port and port.strip():
            check_port(port_spec(port))
        if not chopper.connect(port.strip() if port else None):
            raise HTTPException(503, chopper.error or "could not connect to the chopper")
        return chopper.state(max_age=0.0)

    @app.post("/api/disconnect")
    def post_disconnect():
        chopper.disconnect()
        return chopper.state()

    @app.post("/api/start")
    def post_start(payload=Body(default_factory=dict)):
        wait = _number(_body(payload), "wait_lock") or 0.0
        if not 0.0 <= wait <= MAX_WAIT_LOCK_S:
            raise HTTPException(422, f"'wait_lock' must be 0-{MAX_WAIT_LOCK_S:g} s, not {wait:g}")
        return connected_state(_call(chopper.start, wait_lock=wait))

    @app.post("/api/stop")
    def post_stop():
        return connected_state(_call(chopper.stop))

    @app.post("/api/nudge")
    def post_nudge(payload=Body(default_factory=dict)):
        """Pulse the motor to move a STOPPED blade off where it is sitting.

        ``seconds`` is how long, ``freq`` how hard (the speed it aims for
        during the pulse; the configured frequency is put back afterwards).
        ``degrees`` asks for an angle instead and needs a calibration first —
        this firmware has no position command, so an angle can only ever come
        from having measured one. See Controller.nudge.
        """
        body = _body(payload)
        seconds = _number(body, "seconds")
        degrees = _number(body, "degrees")
        freq = _number(body, "freq")
        if seconds is not None and degrees is not None:
            raise HTTPException(422, "give 'seconds' or 'degrees', not both")
        if seconds is not None and not NUDGE_MIN_S <= seconds <= NUDGE_MAX_S:
            raise HTTPException(
                422, f"'seconds' must be {NUDGE_MIN_S:g}-{NUDGE_MAX_S:g}, not "
                     f"{seconds:g}: below {NUDGE_MIN_S:g} s the firmware's deaf "
                     f"window would swallow the stop and leave the blade running")
        return connected_state(_call(
            chopper.nudge, seconds,
            freq=None if freq is None else int(freq), degrees=degrees))

    @app.get("/api/nudge")
    def get_nudge():
        """What a nudge can do here: the bounds, the ring, and the calibration."""
        geom = chopper.slot_geometry()
        return {"min_seconds": NUDGE_MIN_S, "default_seconds": NUDGE_DEFAULT_S,
                "max_seconds": NUDGE_MAX_S,
                "calibration": chopper.nudge_cal,
                **geom,
                "note": ("this firmware has no position command: a nudge runs "
                         "the motor briefly and the blade coasts. Degrees are "
                         "available only after one nudge has been measured.")}

    @app.post("/api/nudge/calibrate")
    def post_nudge_calibrate(payload=Body(default_factory=dict)):
        """Record how far one measured nudge actually moved the blade.

        REF OUT (PicoScope input E) pulses once per slot, so counting its edges
        across a nudge gives the travel: 36 deg per edge on the MC1F10HP's
        inner ring, 3.6 deg on its outer.
        """
        body = _body(payload)
        seconds = _number(body, "seconds")
        degrees = _number(body, "degrees")
        freq = _number(body, "freq")
        if seconds is None or degrees is None:
            raise HTTPException(422, "give the 'seconds' the nudge ran and the "
                                     "'degrees' it was measured to move")
        try:
            return chopper.calibrate_nudge(
                seconds, int(freq) if freq is not None else 0, degrees)
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    @app.post("/api/settings")
    def post_settings(payload=Body(default_factory=dict)):
        payload = _body(payload)
        restart = _flag(payload, "restart")
        if "blade" in payload:
            raise HTTPException(422, "the blade is changed with POST /api/blade {blade, confirm: "
                                     "true}: the setting must match the blade on the head")
        unknown = sorted(set(payload) - set(SETTING_KEYS) - {"restart"})
        if unknown:
            raise HTTPException(422, f"not a chopper setting: {', '.join(unknown)} (the "
                                     f"settings are {', '.join(SETTING_KEYS)})")
        changes = {k: payload[k] for k in SETTING_KEYS if k in payload}
        return connected_state(_call(chopper.apply, changes, restart=restart))

    @app.post("/api/blade")
    def post_blade(payload=Body(default_factory=dict)):
        payload = _body(payload)
        which = payload.get("blade")
        if which is None or isinstance(which, bool) or not isinstance(which, (int, str)):
            raise HTTPException(422, "'blade' must be a blade index (0-14) or a model such as "
                                     "\"MC1F10HP\"")
        if payload.get("confirm") is not True:
            raise HTTPException(422, "changing the blade needs \"confirm\": true, saying the "
                                     "blade on the optical head is that one: a wrong setting "
                                     "makes every frequency on the page wrong")
        return connected_state(_call(chopper.set_blade, which, confirm=True))

    # --- what drives EXT REF IN -------------------------------------------------
    def need_reference():
        if reference is None:
            raise HTTPException(404, "no external reference source is wired")
        return reference

    def reference_view(st: dict) -> dict:
        view = dict(st or {})
        view.setdefault("label", str(getattr(reference, "label", "external reference")))
        return view

    def check_followable(frequency: float) -> None:
        """Refuse a source frequency the blade cannot follow in its EXT mode."""
        st = chopper.state()
        if not st["connected"] or not st["reference"]["external"]:
            return
        lo, hi = st["freq_range"]
        # The blade's range scaled by D/N is rarely a whole number; a hair of
        # slack keeps the page's own end-of-range value from being refused.
        if lo * (1 - 1e-9) <= frequency <= hi * (1 + 1e-9):
            return
        ring = st["reference"]["ring"]
        where = "" if ring == "single" else f" {ring} ring"
        n, d = st["nharmonic"], st["dharmonic"]
        raise HTTPException(422, f"{frequency:g} Hz at EXT REF IN is outside {lo:g}-{hi:g} Hz, "
                                 f"what the {st['blade']['model']}{where} can follow in "
                                 f"{st['reference']['name']} with N/D = {n}/{d} (it locks to "
                                 f"f_ext x {n}/{d})")

    @app.get("/api/reference")
    def get_reference():
        source = need_reference()
        return reference_view(_call(source.state))

    @app.post("/api/reference")
    def post_reference(payload=Body(default_factory=dict)):
        source = need_reference()
        payload = _body(payload)
        frequency = _number(payload, "frequency")
        on = payload.get("on")
        if on is not None and not isinstance(on, bool):
            raise HTTPException(422, f"'on' must be true or false, not {on!r}")
        if frequency is None and on is None:
            raise HTTPException(422, "give 'frequency' (Hz), 'on' (true or false), or both")
        if frequency is not None and frequency <= 0:
            raise HTTPException(422, f"'frequency' must be above 0 Hz, not {frequency:g}")
        target = frequency
        if target is None and on:
            # Switching on keeps the source's present frequency, which has to be
            # one the blade can follow just as much as a new one does.
            target = _call(source.state).get("frequency")
        if target is not None:
            check_followable(float(target))
        try:
            return reference_view(source.set(frequency=frequency, on=on))
        except NotAllowed as exc:
            raise HTTPException(409, str(exc))
        except Exception as exc:
            raise HTTPException(_status_of(exc), _detail(exc))

    return app


def serve(chopper: Chopper, host: str = "127.0.0.1", port: int = 8040) -> None:
    import uvicorn
    app = create_app(chopper)
    # Bounded so Ctrl+C always reaches the lifespan's close(), which releases
    # the COM port for the next program that wants it.
    config = uvicorn.Config(app, host=host, port=port, timeout_graceful_shutdown=5)
    server = uvicorn.Server(config)
    app.state.server = server
    server.run()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Control a Thorlabs MC2000B optical chopper from the browser.")
    parser.add_argument("--com", default="auto",
                        help="the chopper: auto (the one MC2000B on USB), sim (the "
                             "simulator, no hardware) or a COM port such as COM9")
    parser.add_argument("--port", type=int, default=8040)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    serve(Chopper(args.com), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
