# thorlabs-mc2000b — Development Session Log

Running, chronological record of development for **this repo only** (`thorlabs-mc2000b`, the
Thorlabs MC2000B optical chopper). It sits inside `xsphere-daq` beside the generator and the
scope. Changes to the parent's panel, shell or launcher are logged in *that repo's*
`docs/session-log.md`, and the generator's CH2 reservation in
`xsphere-rigol-dg822/docs/session-log.md`: write to the log of the repo you're modifying.

Scope of this log: the `mc2000b` package (driver, simulator, CLI, web page), `tools/`, the
tests, and this repo's docs.

Newest entries first. Keep entries short and factual; convert relative dates to absolute.
See the [README](../README.md) for the operating manual and [DESIGN.md](DESIGN.md) for why the
code is shaped the way it is.

---

## 2026-11-02 — `nudge`: moving a stopped blade off the beam, with no position command

A stopped blade coasts to an arbitrary angle, which on a 10-slot ring is about
even odds of sitting across the beam. Lucas asked for a nudge, ideally 18° —
blocked to clear.

**What the instrument can and cannot do.** Firmware 4.16's own command list
(`docs/transcripts/fw-4.16.md`) has no position command: no jog, no move-to-angle,
no readout of where the blade is. `phase` shifts REF OUT's timing while the blade
*runs*; it does nothing to a stopped one. The motor is a spindle driven at a
frequency. So the only lever is a short run, and three numbers bound it:

- the motor's slowest setting is 2 rev/s (`blades.py`: every range is the track's
  slots × 2–100 rev/s) = 720 °/s, at which 18° is **25 ms**;
- the firmware goes deaf ~75–100 ms after storing a set, so the shortest
  `enable=1` … `enable=0` this driver can send is `SETTLE_S` = **150 ms**. That is
  the quantum; no smaller nudge exists;
- but the blade does not reach 2 rev/s in 150 ms — most of so short a pulse is
  acceleration, and it coasts after the stop. Actual travel is motor dynamics.

**So an angle can be measured, never commanded.** `Controller.nudge` takes
`seconds` (how long) and `freq` (how hard — the speed the motor aims for during
the pulse, defaulting to the ring's minimum, the gentlest available). The
configured chopping frequency is saved and **always** restored, in a `finally`:
a nudge must not quietly retune the experiment. It refuses while the blade runs,
and stops the motor in a `finally` so an interrupted nudge can never leave it
spinning.

`calibrate_nudge(seconds, freq, degrees)` records one measured nudge, after which
`nudge(degrees=18)` works — scaled linearly from that point and always reported as
an estimate, since travel is not linear in duration. The rig can measure it:
REF OUT is cabled to PicoScope input E and pulses once per slot, so counting edges
across a nudge gives 36°/edge on the MC1F10HP's inner ring, 3.6° on its outer.
**Nothing is calibrated yet** — the number has to come off the hardware.

`slot_geometry()` reports the ring, its slot count, °/slot and the blocked-to-clear
half-step (36° and 18° on this blade), which is what the page's "½ slot" button
uses once a calibration exists.

New: `POST /api/nudge {seconds?|degrees?, freq?}`, `GET /api/nudge` (bounds,
geometry, calibration), `POST /api/nudge/calibrate`. The page gains a nudge button
with duration and strength next to start/stop, and a "18°" button that appears
only once calibrated. 579 tests pass; the parent's 187 pass. **Simulator only —
the real chopper has not been nudged.**

## 2026-11-02 (evening) — Run on the chopper; the simulator corrected to what it measured

**Hardware, through the driver** (COM9, the operator's go-ahead; every setting recorded first
and restored after, checked equal):
- Read-only status works, including the `#` sync line: 4.16 answers it like any undefined
  command.
- Spin, INT-INNER: standby to a held lock at 100 Hz in 11.5 s; a live retune to 150 Hz
  re-locked in 7.8 s; phase 90 kept the lock; REF OUT (INNER) read 100 then 150. A reference
  change while running was refused by the driver, nothing sent.
- `tests/test_hardware.py` with `MC2000B_PORT=COM9 MC2000B_SPIN=1`: 7 passed (26 s).

**Two facts the simulator had wrong, now measured and fixed** (sim.py, SIM_ASSUMPTIONS, the
README, DESIGN §1, and the tests that encoded them):
- A reference change between rings **keeps the blade's speed**: INT-INNER 258 to INT-OUTER reads
  `freq?` 2580. The simulator kept 258, slowing its blade tenfold, and the ring-change notes
  added in the review were tested against that.
- `input?` is **not** EXT REF IN in an INT mode: it is the internal reference, latched (0 at
  power-on, 100 and 150 while running, 150 after the stop; CH2 off throughout). The 258 the
  integration pass read was that latch, left by the morning's accidental spin, not CH2 driving
  the input. `ext_input_hz` is now null outside EXT modes.

**Renamed** `--port` (the chopper) to `--com` in the CLI, the standalone page and
`tools/probe.py`: `--port` is the HTTP port everywhere else in xsphere-daq, and the page's
`--http-port` is now `--port`.

**Not yet measured:** anything with a signal on EXT REF IN (EXT modes, lock to CH2, what the
blade does when the reference disappears). The generator's session in the live panel went stale
at 16:26 (the DG822 re-enumerated on USB; the panel's writes are refused), so CH2 could not be
driven; see the parent log.

**COM9 is briefly held by something else now and then** (seen twice: an open got "in use", and
the next one, a second later, worked). The panel's connect retries a busy port a few times.

566 passed, 8 skipped (the hardware tests, without `MC2000B_PORT`).

---

## 2026-11-02 — review fixes (safety and fitness)

Two reviews (safety, fitness) against the simulator; every finding read against the code.
Fixed, each with a regression test:
- **The sync line is `#` CR, not a bare CR.** A CR completes whatever partial line waits in
  the chopper's input, so a write cut short (`enable=1` without its CR) or a half-typed line
  would have run on the next connect. `#` makes it a refused line (`enable=1#`), and the driver
  warns. `protocol.frame()` now refuses an empty line. What 4.16 answers to `#` is not
  measured (SIM_ASSUMPTIONS); the driver takes any error under the echo `#`.
- **POSTs must be JSON from the page's own origin** (415, 403): a form or no-cors fetch from
  another page could start the blade. `/api/connect` switches ports only from disconnected,
  and only to auto, sim, the configured port or a port that is an MC2000B by USB descriptor.
- **`apply(restart=True)` leaves the blade stopped after a failed set**, and every partial
  failure names the settings already changed. It used to start the blade again half applied.
- **`locked` needs REF OUT to agree** with the raw `locked?` (a latch), and `wait_locked()`
  wants it held 0.5 s, so a latch left from a stop is not reported as a lock during spin-up.
- A frequency asked for with a new reference is always sent; a ring change notes the beam's
  new rate.
- **A set whose reply is late is read back, not re-sent** (a slow `enable=1` went out four
  times); the reply timeout has a 0.5 s floor (CLI `--timeout` too).
- `_reread` cannot recurse; a `state()` that cannot be read drops the link instead of holding
  the port behind a blank state; a failed action marks the cached state stale.
- `MC2000B.set("blade")` is refused (only `set_blade(confirm=True)`), and `set_blade` sends
  nothing for the blade already set.
- Every exchange marks the link out of step from its write to a clean reply, so Ctrl+C in
  the middle makes the next exchange probe first.
- pyserial's timeout is set once (it re-applied the port configuration on every read).
- The beam's ring: `Blade.beam_ring`, `state()["blade"]["beam_ring"]`, `describe()` and the
  CLI summary lead with the beam's rate ("set to chop at 30 Hz on the inner ring (INT-OUTER:
  300 Hz on the outer ring)"), the page tags that ring; CLI help and epilog warn about
  INT-OUTER.
- `--json` `error_type` is one documented word per condition (`cli.ERROR_TYPES`); the
  contract's wording fixed (`--help`, which commands carry the state, `freq_range`).
- The page: the run line follows the lock, the pills read "no contact" when the service is
  lost, dead `toast`/`#stat`/CSS removed. The port-in-use error says what to do. SIM_DEVICE
  lives in sim.py. No absolute interpreter paths. The COM250 test runs on a fake kernel32:
  the suite opens no port. requirements.txt names the test dependencies.
- Docs: README, DESIGN (§2, new §10 web API, §11 beam ring), SIM_ASSUMPTIONS (blade range,
  whitespace in sets, long integers, enable=1 clearing the latch, the deaf window keeping two
  bytes, `input?` 258 in INT-INNER, the probe), and the panel's shutdown stop (it stops the
  blade; Chopper.close() does not). This log is newest first again.

Rejected: the "panel integration does not exist" finding (it has landed in the parent:
`--chopper`, the `/chopper` mount, `protect_ext_ref`); the "test count out of date" in the
first entry (a dated entry records the count of its day).

Verified on the simulator only; no serial port opened. `python -m pytest tests -q`: 566
passed, 8 skipped. `tests/test_hardware.py` with `MC2000B_PORT=sim MC2000B_SPIN=1`: 7 passed.
`cli selftest`: 20 of 20. The parent's `tests/test_panel_chopper.py`: 13 passed. The page,
served on the simulator, locked, stopped and showed "no contact" with its fetches cut.

## 2026-11-02 — integration pass

The five parts now meet one contract. Fixed:
- 409 versus 422 hung on the wording of a message. A new `NotInStandby(NotAllowed)`
  (errors.py) is raised for every "the blade is running" refusal, by driver.validate and by
  Chopper.apply, and the web app maps that class to 409 and every other NotAllowed to 422.
- The CLI reached into `Chopper._driver` for the "?" listing, the reply timeout and the
  clock. Chopper now has `timeout=` (used from the connect handshake on, which the old
  after-connect assignment missed), `commands()`, `clock()` and a read-only `driver`.
- "Already running: send no second enable=1" lived only in the CLI. It is in
  `Chopper.start()` now, so the page, the panel and the CLI behave the same.
- `Blade.ref_name(-1)` / `output_name(-1)` indexed from the end; now refused.
- The CLI's `discover` listed the simulator with `"simulated": true`, the web API with
  `"sim": true`; both use the web API's entry now.
- The refusal reads "reference changes only in standby" for one setting.

Checked: every STATE field the page's JS reads exists, every fetch matches an endpoint's path,
method and body, and the CLI's set flags map onto apply()'s keys. `import mc2000b` loads no
transport, ports, fastapi or pyserial and opens nothing.

**On the chopper (read-only).** `cli --port auto --json status` found COM9 by its USB
descriptor and read the rig's settings, standby; `cli --port COM9 --json id` read
`THORLABS MC2000B Optical Chopper vers 4.16`. Only queries were sent, plus the driver's bare
CR. One new measurement: `input?` read 258 in INT-INNER, so EXT REF IN is measured in an INT
mode too (SIM_ASSUMPTIONS 6) and CH2 was driving it at 258 Hz at the time.

## 2026-11-02 — The chopper connected and characterised; a driver for it

**Context.** A Thorlabs MC2000B optical chopper was connected to the rig PC by USB. Its EXT REF
IN is cabled to Rigol DG822 CH2 (CH1 stays the nebulizer) and its REF OUT to PicoScope 4824A
input E.

**On USB.** FTDI FT232R (VID 0403, PID 6001), FTDI serial 1904305195-05, USB product string
"MC2000 Optical Chopper", COM9 (the `PortName` of its `FTDIBUS` child).

**Characterised over USB**, firmware 4.16, blade MC1F10HP (index 6), with raw serial writes,
before the driver existed. `docs/transcripts/fw-4.16.md` is the byte-for-byte record.
- Every reply ends with `"\r> "`, the only reliable terminator: an error reply
  (`Command error> CODE`) holds a `>` of its own.
- Three error codes: CMD_NOT_DEFINED (unknown keyword, wrong case, any whitespace, an empty
  line), CMD_ARG_INVALID (not a whole number), CMD_ARG_RANGE_ERR.
- freq and phase take whole numbers only (`258.5` refused), though the manual claims 0.1 Hz.
- **The deaf window.** After a stored set (freq, phase, dharmonic, sometimes nharmonic; not
  intensity), a line sent within 75-100 ms of the prompt arrives cut to its first two
  characters.
- **`enable=2` is accepted and starts the motor**: any nonzero enable runs it.
- `locked?` still reads 1 after a stop; `refoutfreq?` reads 0 in standby; `input?` 0 with CH2
  off. The `?` list is 918 bytes and includes `restore` (a factory reset) and `text`.
- The unit as found, and as left: blade 6, freq 258, phase 0, N 1, D 1, ref 1 (INT-INNER),
  output 2 (INNER), intensity 9, verbose 0, oncycle 50, enable 0.

**The accidental spin, 15:16-15:17.** A probe line meant to send `ref=4`, right after
`dharmonic=1`, arrived as `re` inside the deaf window and ran nothing; the next line,
`enable=2`, was accepted and started the motor. The blade ran about a minute at 258 Hz
(INT-INNER) until `enable=0` stopped it, and every setting was put back. Both findings shaped
what followed: the driver waits out the deaf window after every set and proves the chopper is
reading before the next line, it can send no enable but 0 and 1, and the new probe can write
only queries.

**The driver built** (the `mc2000b` package):
- `protocol.py`: framing to `"\r> "`, echo checks, and the last guard before the wire: never
  `restore`, `text`, `verbose=1` or an enable but 0 and 1.
- `transport.py`: the COM port through kernel32 by ctypes (the rig PC has no pyserial), or
  pyserial when it imports; every OS failure in words. `ports.py`: the chopper found by its USB
  product string through SetupAPI, with no port opened.
- `driver.py` (`MC2000B`): a 150 ms settle after every set, then a bare CR and its answer;
  damaged lines sent again; every set validated against the installed blade first and read
  back after; verbose turned off on connect.
- `controller.py` (`Chopper`): what the DAQ holds. connect, disconnect, close and state never
  raise; one STATE dict; cached, coalesced reads; `apply()` checks a whole change first, sends
  only what differs, and restarts the blade around standby-only settings when asked to.
- `sim.py`: firmware 4.16 byte for byte (`tests/test_sim.py` replays the transcript), with a
  PLL, REF OUT, EXT REF IN and a ManualClock; `SIM_ASSUMPTIONS` lists what is assumed.
- `cli.py` (`--json` for agents, exit codes, `selftest`), and `webapp.py` with `static/` (the
  page, `/api`, and a `reference` hook the panel fills with generator CH2).
- `blades.py`: the 15 blades of the user guide (§8.2-8.4, §12.1). `errors.py`.

**Tools, tests, docs.**
- `tools/probe.py`: a read-only dump of every query through the package's own transport and
  protocol layer. It writes only the lines of its fixed tuple of `?` queries (`Link.ask()`
  refuses anything else), does not connect the driver (which would turn verbose off), and
  reports verbose instead. `--port` defaults to auto-detection; `sim` for the simulator;
  `--json` for a script.
- `tests/test_hardware.py`: skipped unless `MC2000B_PORT` is set. Read-only by default:
  identity and firmware, every setting parses and fits the blade, verbose is 0, the command
  list, the driver and the controller connect. Every port goes through `Guarded`, which keeps
  any line but a query and the bare CR off the wire. With `MC2000B_SPIN=1` as well, a spin: 10
  rev/s on the present reference ring, the lock, frequency and phase changed while running,
  every standby-only setting refused by the driver with nothing sent, a stop, and a `finally`
  that stops again, puts back frequency and phase, and compares every setting with the record.
  Its guard admits only `enable=0`, `enable=1`, `freq=` and `phase=`. `MC2000B_PORT=sim` runs
  all of it on the simulator.
- README, DESIGN.md, this log, requirements.txt, .gitignore, .gitattributes.

**Verified, on the simulator only.**
- `python -m pytest tests -q`: 484 passed, 8 skipped (the 7 tests of `test_hardware.py` and
  `test_transport.py`'s `test_hardware_id`, all waiting for `MC2000B_PORT`).
- `tests/test_hardware.py` with `MC2000B_PORT=sim`: the six read-only tests pass, and with
  `MC2000B_SPIN=1` the spin passes and ends as it found the simulator. Both runs were in a
  process where every real-port path in the package had been replaced by one that raises, and
  it recorded no attempt.
- Scratch checks, not part of the suite: the spin's `finally` with failures injected (no lock,
  a wrong REF OUT, a driver that would send a standby-only set, the link lost mid-spin) put the
  settings back each time, the guard kept the bad set off the wire, and a lost link reports
  that the blade may still be spinning. The probe wrote only its queries, survived a deaf
  window by asking again, reported verbose and left it, and sent nothing after `id?` to an
  instrument that is not an MC2000B.

**Not yet on the chopper.** The driver, the CLI, the page, the probe and the hardware tests have
been exercised on the simulator; none has been validated on the unit. The next steps, each
with the panel's Chopper tab disconnected: `tools/probe.py`; `tests/test_hardware.py` with
`MC2000B_PORT=COM9`; then, at the operator's word, `MC2000B_SPIN=1`, whose printout settles
what `SIM_ASSUMPTIONS` waits for (time to lock, whether `locked?` clears at a start, what
`refoutfreq?` reads while the blade runs).

**Next.** The parent panel mounts the page at `/chopper` with `--chopper auto | sim | off |
COMn` and couples CH2 and scope input E (logged in `xsphere-daq/docs/session-log.md`). Then
the hardware steps above.
