# thorlabs-mc2000b

Control for the **Thorlabs MC2000B** optical chopper as used in the xSphere experiment's
fast-control system: a driver written against the firmware as measured on the rig, a
command line for scripts and AI agents, and a web page. The xsphere-daq panel mounts the
page as its Chopper tab; it also runs perfectly well on its own.

> **Hardware:** MC2000B, firmware 4.16, blade MC1F10HP, on COM9 of the rig PC
> **Communication:** USB serial (FTDI FT232R, VID 0403 PID 6001), 115200 8N1, no flow control

---

## On the rig

```
 Rigol DG822 CH2 ──BNC──► EXT REF IN ┐                 ┌ REF OUT ──BNC──► PicoScope 4824A input E
 (CH1 is the nebulizer)              └─── MC2000B ─────┘                  (ai4 in the DAQ files)
                                              │ USB, COM9
                                         xsphere-daq panel (/chopper)
```

Both BNCs have electrical rules, and getting them wrong costs hardware or data.

**EXT REF IN** takes TTL/CMOS: 0-5 V, high above 2 V, low below 0.8 V, into 200 Ω, current
limited at 25 mA. Thorlabs rates it 0-5 V and warns that continued over- or under-voltage
degrades or damages the unit. So generator CH2 must be a **0-5 V square with its load setting
at High-Z**. The DG822 is a 50 Ω source and its load setting changes only what it displays:

| CH2 load setting | 0-5 V programmed gives, open circuit | across the 200 Ω input |
|---|---|---|
| High-Z | 0-5 V | 0-4 V (a TTL high) |
| 50 Ω | 0-10 V | 0-8 V: over the rating |

**The panel enforces this**, not this repo: it reserves CH2 in the generator's session with a
0-5 V envelope at High-Z, and the session then refuses to switch CH2 on, or to rewrite its
levels while it is on, outside that envelope (`xsphere-rigol-dg822/docs/DESIGN.md` §7).
Nothing here drives the generator.

**REF OUT** is TTL, 0-5 V typical, from 200 Ω, and wants at least 500 Ω of load: never a 50 Ω
terminator on that cable. Scope input E (1 MΩ) is fine. Set E to the **±10 V range**: on
±5 V the top of the signal clips.

## Quick start

No chopper needed: the simulator speaks firmware 4.16 byte for byte.

```bash
python -m mc2000b.cli --com sim status
python -m mc2000b.cli --com sim selftest           # every command, simulator only
python -m mc2000b.webapp --com sim --port 8040
```

Open <http://127.0.0.1:8040/>. Against the chopper, drop `--com sim` (`auto`, the default,
takes the one MC2000B on USB) or name the port:

```bash
python -m mc2000b.cli discover                       # which COM port; opens none
python -m mc2000b.cli status
python -m mc2000b.cli set --freq 300 --phase 90
python -m mc2000b.cli start --wait-lock 10
python -m mc2000b.cli stop
```

There is no packaging: run from the repository root.

## Three ways in

### Python

```python
from mc2000b import Chopper

chopper = Chopper("auto")              # "auto", "sim" or "COM9"; opens nothing yet
if chopper.connect():                  # False, with chopper.error saying why
    chopper.apply({"frequency": 300, "phase": 90})
    chopper.start(wait_lock=10)
    print(chopper.describe())          # MC1F10HP running, chopping at 300 Hz on the inner
                                       # ring (INT-INNER), locked; REF OUT 300 Hz
chopper.close()                        # releases the port; the blade keeps running
```

`describe()` and the CLI's summary lead with the rate the **beam** is chopped at. On the
MC1F10HP the beam goes through the inner ring whatever the reference: in INT-OUTER the
frequency setting is the outer ring's, and `set --ref INT-OUTER --freq 300` chops the beam at
30 Hz. `state()["blade"]["beam_ring"]` names that ring (`null` on a dual blade, where each ring
chops a beam of its own), and `apply()` notes what a change of reference ring does to it.

`Chopper` is what the CLI, the page and the panel hold. `connect()`, `disconnect()`, `close()`
and `state()` never raise: no chopper, a port in use or an unplugged cable become
`connected: false` and an `error` that says why. The actions raise `ChopperError`
subclasses whose text is written for the operator: `NotAllowed` for a refusal made before
anything was sent, `CommandError` when the chopper refused, `TransportError` when the link is
gone. `apply()` checks a whole change before sending any of it and sends only what differs;
if a set fails part way, its error names what had already changed, and a blade it stopped for
a restart is left stopped. `state()` is the dict the web API returns; its `locked` needs REF
OUT to agree with the raw `locked?` (which latches), and `start(wait_lock=)` wants the lock to
hold for half a second.

Underneath it, `MC2000B` is the driver, one exchange at a time:

```python
from mc2000b import MC2000B

with MC2000B.open("sim") as c:         # or "COM9"
    c.settings()                       # {'blade': 6, 'ref': 1, 'output': 2, 'freq': 258, ...}
    c.set_frequency(300)               # checked, sent, waited out, read back
```

### The command line, and `--json` for agents

`python -m mc2000b.cli <command>`. Each command connects, acts and releases the port, and what
it did outlasts it: a blade started by `start` keeps spinning until `stop`.

| Command | |
|---|---|
| `discover` | the choppers on USB, by USB descriptor: opens no port |
| `status` | every setting and reading, and a one-line summary |
| `id`, `commands` | `id?`, and the chopper's own command list |
| `set` | any of `--freq --phase --ref --output --harmonic --divider --intensity --oncycle`; `--restart` for the standby-only ones while the blade runs |
| `start [--wait-lock S]`, `stop` | `enable=1`, `enable=0` |
| `wait-lock [--timeout S]` | wait for the running blade's lock |
| `blade [INDEX\|MODEL --yes]` | show the blade setting, or change it |
| `selftest` | every command against one simulator; never hardware, whatever `--com` says |

Global options: `--com auto|sim|COMn`, `--json`, `--timeout S` (per reply, 0.5-60 s).

With `--json` it prints exactly one JSON object and nothing else (`--help` alone prints help
text). Success is `{"ok": true, "command": ..., ...}`: `status`, `start`, `stop`, `set`,
`blade` and `wait-lock` carry the chopper's state and a `"summary"` line, `discover`, `id`,
`commands` and `selftest` their own fields. Failure is `{"ok": false, "error": "<why>",
"error_type": ..., <the state, when the chopper was reached>}`, where `error_type` is one
word, the same whichever command met the condition: `usage`, `unavailable`,
`not_in_standby`, `refused`, `rejected`, `protocol`, `not_locked`, `not_running`, `failed`,
`interrupted`, `internal` (`--help` explains each; `mc2000b.cli.ERROR_TYPES`). Exit codes: 0
ok; 1 refused or failed (nothing unsafe was sent); 2 bad arguments (nothing was sent); 3
chopper unavailable (not found, port in use, link lost); 130 interrupted. Nothing leaves as a
traceback.

`--com sim` starts every command from the rig's settings and forgets them at exit, so `start`
then `status` on the simulator shows standby: hardware never would.

### The web page

```bash
python -m mc2000b.webapp --com auto --port 8040
```

Start and stop, the settings (standby-only ones with a restart), the blade setting behind a
confirmation, and the connection. The HTTP API is listed in `mc2000b/webapp.py`'s docstring:
`GET /api/state`, `POST /api/start`, `/api/stop`, `/api/settings`, `/api/blade`,
`/api/connect`, `/api/disconnect`. Errors are `{"detail": "..."}`: 409 for a standby-only
setting while the blade spins, 422 for a value it cannot take, 503 for no chopper, a lost link
or a timeout. Never a 500.

Nothing is authenticated, so every POST must be JSON (`Content-Type: application/json`, an
empty `{}` for start and stop) from the page's own origin: anything else is 415 or 403. That
keeps another web page open in the same browser from starting the blade with a form or a
no-cors fetch. `/api/connect` switches ports only from disconnected, and only to `auto`,
`sim`, the port the app was started with, or a port that is an MC2000B by its USB
descriptor.

## In the DAQ panel

The panel mounts the page at `/chopper`:

```bash
python -m xsphere_daq.panel zelux --chopper auto     # the one MC2000B on USB
python -m xsphere_daq.panel zelux --chopper COM9     # this port
python -m xsphere_daq.panel sim   --chopper sim      # simulated, no hardware
python -m xsphere_daq.panel zelux --chopper off      # leave it out
```

The panel owns the lifecycle: it builds the `Chopper` (which opens nothing), connects it on
startup, and on shutdown **stops the blade** and then closes it (`_chopper_safe_stop` in its
`panel.py`): it has just switched CH2 off, so a blade locked to it has lost its reference, and
an unwatched spinning blade is a hazard. The settings stay on the chopper. `Chopper.close()`
itself, the CLI and the standalone page leave the blade as it is. A missing chopper or a port
held by another program shows on the tab as `connected: false` with the reason; the rest of
the panel carries on.

The panel also couples the instruments. It hands the page a hook onto generator CH2
(`create_app(..., reference=...)`), so mounted, the page shows what drives EXT REF IN and can
set its frequency, switch it, and lock the chopper to it, always inside the CH2 envelope
above. Standalone, the page has no external-reference section.

## What to know about the MC2000B

Measured on this unit unless marked as from the user guide; `docs/transcripts/fw-4.16.md` is
the byte-for-byte record.

- **Whole numbers only.** freq and phase are integers on firmware 4.16: `freq=258.5` is
  refused, though the user guide claims 0.1 Hz resolution for this blade.
- **Standby-only settings** (user guide). While the blade runs only frequency and phase change.
  The reference, REF OUT, N, D, on cycle and blade setting change in standby. The driver
  refuses them while the blade runs, naming them; `--restart` (CLI) or `restart` (API) stops
  the blade, changes them and starts it again.
- **Never `restore`**: it is a factory reset. Never `text` (the menu language). Never
  `verbose=1`: the chopper then sends unsolicited status lines that land inside replies. The
  driver turns verbose off if it finds it on.
- **Any nonzero `enable` starts the motor.** `enable=2` is accepted and spins the blade. Only
  `enable=0` and `enable=1` are ever sent.
- **The deaf window.** After a set it stores (freq, phase, dharmonic, sometimes nharmonic; not
  intensity) the chopper stops listening for 75-100 ms after its prompt, and a line sent then
  arrives as its first two characters. The driver waits it out. Typing at the chopper by hand,
  or from code of your own: wait 150 ms after a set before the next line.
- **A line left half-typed waits in the chopper.** Bytes without their CR stay in its input
  until a CR arrives, and the next CR runs them, whoever sends it. So the driver never sends a
  bare CR: it syncs with `#` and CR, which turns any leftover (`enable=1`, say) into a line
  that no command matches, and it warns that it found one. If you type at the chopper by hand,
  finish or erase the line before you disconnect.
- **`locked?` latches**: it still reads 1 after a stop, so it means something only while the
  blade runs. `refoutfreq?` reads 0 in standby. `input?` is EXT REF IN only in an EXT mode:
  in an INT mode it is the internal reference, latched after a stop (it read 258 Hz with
  generator CH2 off, left by an earlier spin), so the state reports `ext_input_hz` only in
  EXT modes.
- **A reference change between rings keeps the blade's speed**: INT-INNER at 258 Hz becomes
  INT-OUTER at 2580 Hz on the MC1F10HP. The number follows the ring; the beam does not move.
- **Lock takes seconds**: about 11.5 s from standstill to a held lock at 100 Hz, 7.8 s after a
  live retune (100 to 150 Hz); a phase change keeps the lock (measured 2026-11-02).
- **In an EXT reference mode** the reference ring runs at f_ext × N / D (N, D 1-15, user
  guide), so EXT REF IN must lie in the ring's range × D / N: 20-1000 Hz on the MC1F10HP's
  inner ring at N = D = 1.
- **The blade setting must match the blade on the head** (MC1F10HP, index 6): the chopper
  computes every frequency from it. Changing it takes `--yes` or `confirm`.
- **One program at a time.** Windows opens a COM port exclusively, so the panel, the CLI, the
  standalone page and Thorlabs' own software exclude one another. With the panel running, use
  its Chopper tab, or press disconnect there first (the blade keeps doing what it was doing).

## Install

Nothing to install to drive the chopper on Windows: the serial port goes through the Win32
API by ctypes, so the driver, the CLI and the simulator need only the standard library. The
page needs fastapi and uvicorn. pyserial is optional: used if it is installed, and needed off
Windows. See [`requirements.txt`](requirements.txt).

```bash
pip install -r requirements.txt
```

## Tests

```bash
python -m pytest tests -q
```

Hardware-free: the simulator, stand-ins for kernel32 and pyserial, and USB enumeration that
reads descriptors only. Nothing in the suite opens a serial port (`tests/test_hardware.py` and
`test_transport.py::test_hardware_id` only with `MC2000B_PORT` set). The tests need pytest
and httpx as well (`requirements.txt`).

### On the chopper

In this order, each with the panel's Chopper tab disconnected:

1. **`python tools/probe.py`**: a read-only dump of every query and what it means on the
   installed blade. It can write nothing but its fixed list of queries; `--json` for a report
   a script can read.
2. **`tests/test_hardware.py` with `MC2000B_PORT=COM9`**: read-only checks of the identity
   and firmware, the settings, verbose, the command list, the driver and the controller.
3. **The same with `MC2000B_SPIN=1` as well**: spins the blade at 10 revolutions a second,
   changes frequency and phase while it runs, checks the driver's refusals, stops, and puts
   every setting back. It chops the beam while it runs: read its docstring first.

`MC2000B_PORT=sim` runs the hardware tests against the simulator; do that after changing them.

## Layout

```
thorlabs-mc2000b/
├── mc2000b/
│   ├── errors.py        ChopperError and its kinds
│   ├── blades.py        the 15 blades: rings, slots, ranges, reference and REF OUT codes
│   ├── protocol.py      framing and parsing; the last guard on what reaches the wire
│   ├── transport.py     the serial port: Win32 by ctypes, or pyserial
│   ├── ports.py         which COM port is a chopper, from USB descriptors
│   ├── driver.py        MC2000B: deaf window, echo checks, validation, read-back
│   ├── controller.py    Chopper: never raises at the lifecycle; STATE
│   ├── sim.py           a firmware 4.16 MC2000B in process
│   ├── cli.py           the command line
│   ├── webapp.py        the page's API
│   └── static/          the page
├── tools/probe.py       read-only dump of a real chopper
├── tests/
├── docs/
│   ├── DESIGN.md        why it is shaped this way
│   ├── session-log.md
│   └── transcripts/fw-4.16.md
└── requirements.txt
```

## Status

Built on 2026-11-02, the day the chopper was connected, from the protocol measured that day.
Everything has run against the simulator, which replays that transcript byte for byte; what
the simulator assumes rather than knows is listed in `mc2000b.sim.SIM_ASSUMPTIONS`. On the
unit, so far only read-only commands have run (`cli status` and `cli id` on COM9, the same
day: queries, and the driver's sync line, then still a bare CR). The hardware steps under *On
the chopper* are next, and until the spin has run, treat starting, locking and the run-mode
changes as verified on the simulator only.

Development is tracked in [`docs/session-log.md`](docs/session-log.md); why the code is shaped
the way it is, in [`docs/DESIGN.md`](docs/DESIGN.md).
