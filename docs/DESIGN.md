# MC2000B chopper control: one driver, three front ends

*v1.0, 2026-11-02. Written when the driver was built, the day the chopper was connected.
Grounded in [the firmware 4.16 transcript](transcripts/fw-4.16.md), measured on the rig that
day, which is the authority on what the firmware does; and in the Thorlabs user guide
(TTN102010-D02 Rev B) for what was not measured. Where they disagree, the transcript wins.
The [README](../README.md) is the operating manual; this is why the code has its shape.*

## 1. The protocol, as measured

USB serial through an FTDI FT232R, 115200 8N1, no flow control. A command is a lower-case
keyword, then `=N` (a set) or `?` (a query), then CR. The chopper echoes the line it
received and a CR; a query then gets its value and a CR; every reply ends with the prompt,
`>` and one space:

```
freq?<CR>258<CR>>                                   a query
freq=258<CR>>                                       a set
freq=5<CR>Command error> CMD_ARG_RANGE_ERR<CR>>     a refusal
```

**`b"\r> "` is the only terminator that can be trusted.** An error reply carries a `>` of its
own (`Command error> CODE`). A reader that stops at the first `"> "` stops inside every error
and takes the rest of it for the next reply, and from then on every reply it reads belongs to
the command before. `protocol.py` reads to `b"\r> "`.

**The echo is what the chopper received, not what was sent.** That makes the link checkable:
a line that arrived damaged shows up as an echo that differs from it (§2). Every echo is
checked.

**Errors.** Three codes were seen:

| Code | Seen for |
|---|---|
| `CMD_NOT_DEFINED` | an unknown keyword; the wrong case (`Freq?`); any whitespace, leading or trailing; an empty line |
| `CMD_ARG_INVALID` | a value that is not a whole number: `258.5`, `abc`, nothing after `=` |
| `CMD_ARG_RANGE_ERR` | a whole number out of range: `freq=5` on the inner ring, `phase=361`, `nharmonic=0`, `output=3` on blade 6 |

**Whole numbers only.** freq and phase are integers on firmware 4.16, although the user guide
gives the 10/100-slot blades 0.1 Hz resolution. Every MC2000B value is a non-negative
integer, so the grammar `protocol.frame()` enforces has no sign and no decimal point.

**Timing.** 15-30 ms per query; `enable=0` replied after 184 ms. The `?` command list is 918
bytes; it lists `restore` and `text`, and there is no `dir`.

**Three readings that are not what they look like.** `locked?` still reads 1 after a stop: it
latches, and means something only while the blade runs. `refoutfreq?` reads 0 in standby.
`input?` is EXT REF IN only in an EXT mode. In an INT mode it is the internal reference, and
it latches like `locked?`: 0 at power-on before any run, 100 then 150 while running (a
retune), 150 held after the stop, all with generator CH2 off (2026-11-02). An earlier 258 Hz
reading that looked like CH2 was that latch, left by the accidental 258 Hz spin. The state
therefore reports `ext_input_hz` only in EXT modes.

**A reference change between rings keeps the blade's speed.** INT-INNER at 258 Hz switched to
INT-OUTER reads `freq?` 2580 (the MC1F10HP's outer ring has 10x the slots): the number is the
new reference ring's, and the beam's chopping rate does not change.

## 2. The deaf window

After a set it stores, the firmware stops reading for a while after its prompt, and a command
sent in that time arrives as its first two characters and its CR:

```
freq=258<CR>>        then at once "freq?":   fr<CR>Command error> CMD_NOT_DEFINED<CR>>
phase=0<CR>>         then at once "phase?":  ph<CR>Command error> CMD_NOT_DEFINED<CR>>
dharmonic=1<CR>>     then at once "ref=4":   re<CR>Command error> CMD_NOT_DEFINED<CR>>
```

Measured with no-op sets, then `id?` after a delay counted from the set's prompt:

| Set | Delay after its prompt | The `id?` |
|---|---|---|
| `phase=0` | 0, 25, 50, 75 ms | cut to `id`: CMD_NOT_DEFINED |
| `phase=0` | 100 ms and more | intact |
| `intensity=9` | 0 ms and more | intact |

Seen after freq, phase, dharmonic and, sometimes, nharmonic; not after intensity. After
blade, ref, output and oncycle it was not measured, and is assumed.

A cut line is rarely dangerous by itself, because two characters are almost never a command.
The danger is that the command it replaced never ran, and a script that does not read the echo
carries on as though it had. That is half of how the motor was started (§3).

The driver (driver.py) keeps its own commands out of the window rather than making a hit
unlikely, and when a command is cut anyway (a front-panel set, a window longer than
measured) it notices and sends it again:

1. After every set it waits `SETTLE_S`, 150 ms from the set's prompt, past the measured 75-100.
2. It then sends the probe, `#` and CR, and reads until the probe's own reply (an error under
   the echo `#`). Two bytes fit whole in what the window keeps, and the chopper can answer
   only once it reads again, so the next command goes after that answer, never inside a
   window, however long the window really is. `tests/test_driver.py` runs its random session
   with SETTLE_S at 0 and loses nothing.
3. The driver's lock is held from the set to that answer, so no other thread's command can
   land in the window.
4. Every exchange marks the link out of step from its write until a clean reply, so one cut
   short by an exception (Ctrl+C, a dying port) leaves the next exchange to probe first.
5. An error under another echo (a cut `fr`) means nothing ran: the driver resynchronises and
   sends the same line again, up to three more times. A set is an absolute value, so sending
   it twice leaves the chopper where once would have.
6. No reply in time: a query is sent again the same way, but a set may have run with its
   reply merely late, so the driver resynchronises and reads the value back, and sends it
   again only if the chopper does not hold it. A slow `enable=1` is sent once, not four times.
   The reply timeout cannot be set below 0.5 s (enable=0 took 184 ms).
7. A reply with no error under another echo means some other command ran, and the stream is
   not what the driver thought: it re-reads every setting (once, never recursively) and raises
   ProtocolError naming both lines.
8. Every set is read back.

The cost is about 0.2 s per set: the 150 ms settle, then one probe exchange and the
read-back query at the measured 15-30 ms each.

**Why the probe is `#` and not a bare CR.** Bytes that arrive without their CR wait in the
chopper's input until a CR comes, and the next CR runs them, whoever sends it. A write cut
short (`enable=1` sent, its CR not) or a line typed in a terminal and never entered would be
run by a bare CR on the next connect: `enable=1` would start the motor, `restore` would reset
the unit. `#` is in no command, so whatever stood before it becomes a line the firmware
refuses, as it refuses `freq=258.5` (CMD_ARG_INVALID) and `freq? ` (CMD_NOT_DEFINED), and the
driver warns that it found one. What firmware 4.16 answers to `#` itself was not measured
(the bare CR was): the driver takes any error code under the echo `#`, and a connect that gets
something else fails as "does not answer" rather than guessing.

## 3. `enable=2`, and how it was found

`enable=N` starts the motor for any nonzero N. `enable=2` is accepted with a bare prompt, and
the blade spins up.

It was found the hard way. **On 2026-11-02 an earlier probe started the motor this way**,
while the error codes were being characterised with raw serial writes. It sent `ref=4` right
after `dharmonic=1`; the line arrived as `re`, inside the deaf window, and ran nothing. Its
next line, `enable=2`, was accepted, and the motor started. The blade ran about a minute at
258 Hz on the inner ring, 15:16-15:17, until `enable=0` stopped it, and every setting was put
back as the unit had been found.

That is why the driver refuses it, in three places:

- **`driver.validate()`**: enable takes True, False, 0 or 1. Not 2, not `"1"`, not 1.0.
- **`protocol.frame()`**, the last code before the wire: whatever the layers above get wrong,
  it frames no `enable=` but `enable=0` and `enable=1`. `tests/test_protocol.py` feeds it
  60,000 random strings built from the dangerous pieces and checks what comes out.
- **The simulator does what the hardware does**: `enable=2` starts its motor. A simulator
  that refused it would hide a driver that sent it. `tests/test_driver.py` drives every path
  through the driver and checks that no other enable reached the simulated wire.

And it is why `tools/probe.py` exists as it does: a dump of every query through the package's
protocol layer, which can write nothing but its fixed list of queries.

## 4. Never sent

| Line | Why |
|---|---|
| `restore` | a factory reset: every setting, the blade setting with them |
| `text=N` | the front panel's menu language |
| `verbose=1` | unsolicited status lines over USB, which land inside replies and corrupt the stream |
| `enable=N` for N other than 0 and 1 | starts the motor (§3) |

`frame()` refuses `restore` and `text` anywhere in a line, and any `enable=` or `verbose=` but
the safe ones, before its grammar check, so the refusal names the danger rather than calling
it a malformed command. If the driver finds verbose on when it connects, it turns it off and
says so in its notes: the one set it makes unasked, and the reason connecting the driver is
not read-only.

## 5. Layering

```
mc2000b/
  errors.py      ChopperError: TransportError (ChopperTimeout), ProtocolError, CommandError,
                 NotAllowed. Every layer raises these, with the operator's words in them
  blades.py      the 15 blades of the user guide: rings, slots, ranges, and what the
                 blade-dependent ref and output codes mean
  protocol.py    framing and parsing, no I/O; the last guard on what reaches the wire
  transport.py   bytes to and from a COM port: Win32 by ctypes, or pyserial
  ports.py       which COM port is a chopper, from USB descriptors; opens nothing
  driver.py      MC2000B: one exchange at a time; deaf window, echo checks, validation,
                 read-back
  controller.py  Chopper: what the DAQ holds; never raises at the lifecycle; STATE; caching
  sim.py         a firmware 4.16 MC2000B in process, behind the transport interface
  cli.py         the command line; --json for agents
  webapp.py      the page and its /api; the panel mounts it at /chopper
```

The arrows point one way. `protocol` knows nothing of ports, `transport` nothing of the
protocol; the driver is the only code that writes to a transport; the controller is the only
thing the front ends hold. None of the three front ends holds instrument logic: a rule that
belongs to the MC2000B (a range, a standby-only setting, the enable guard) is fixed once, in
the layer that owns it, and all three inherit it. The simulator sits under the transport
interface, so in a simulated run every layer above it is the real code.

Importing costs nothing. `import mc2000b`, or building a `Chopper`, opens no port, and
transport.py and ports.py, which reach for kernel32, SetupAPI or pyserial, load only when a
chopper is looked for or opened. pyserial is optional: the rig PC does not have it, and the
Win32 backend is a stock-Python ctypes binding of CreateFileW, ReadFile and WriteFile.

## 6. Never raise at the lifecycle

The chopper is one instrument in a panel that also runs the cameras, the generator and the
scope. The cost of a missing chopper must be the chopper, never the panel. So
`Chopper.connect()`, `disconnect()`, `close()` and `state()` never raise, and every failure
becomes `connected: false` and an `error` in words:

| Condition | `error` |
|---|---|
| No MC2000B on USB | `no MC2000B found on USB (is it plugged in and switched on?)` |
| Two of them | `2 MC2000B choppers found (COM9, COM12): name the one to use as the port` |
| No such port | `COM250 does not exist (is the chopper plugged in and powered?)` |
| Port in use | `COM9 is in use by another program: if that is the DAQ panel, press disconnect on its Chopper tab (the blade carries on as it is); else close the other program (Thorlabs' own software?)` |
| Something there that does not answer | `the chopper on COM9 does not answer (the probe got no reply in 3 tries): is it switched on?` |
| Something there that is not an MC2000B | `COM9 answered id? with ...: that is not an MC2000B` |
| Unplugged mid-session | `lost the chopper: ...`, at the next read |

The actions (start, stop, apply, set_blade) do raise, because their caller has to show why
they did not happen: NotAllowed for a refusal before anything was sent, CommandError when the
chopper refused, TransportError when the link is gone (and the Chopper has then
disconnected). The front ends turn those into their own vocabulary: the CLI into one line and
an exit code (1 refused, 2 bad arguments, 3 unavailable), the page into 409 (a standby-only
setting while the blade runs), 422 (a value it cannot take) or 503 (not connected, a lost
link, a timeout). Neither ever shows a traceback. `find_choppers()` never raises either.

Closing never stops the blade. The chopper is a stand-alone instrument that holds its own
lock, and a CLI command that exits, a closed page or `Chopper.close()` must not change the
light on the experiment. The xsphere-daq panel is the one exception, by its own choice: on
shutdown it stops the blade before it closes (`_chopper_safe_stop` in its `panel.py`), because
it has just switched CH2 off and an unwatched spinning blade is a hazard.

An action that fails part way says so in its error: `apply()` names the settings it had
already changed, and a blade it stopped for a restart is left stopped rather than started
again in a half-applied configuration (an EXT mode at the old N, chopping at a rate nobody
asked for). A `state()` that cannot be read (a blade or reference code this driver does not
know) drops the link, so the port is released and the next connect really reconnects.

## 7. Threading

- **One process owns the port.** Windows opens a COM port exclusively, so the panel, the CLI,
  the standalone page and Thorlabs' software exclude one another. That is enforced by the
  operating system, not here.
- **The driver** holds one RLock around every exchange, and across set, settle, bare-CR
  answer and read-back, so no thread can put a command in a deaf window. `tests/test_driver.py`
  runs four writer threads and a reader on one driver and checks that the simulated firmware
  acted on exactly the lines written, in order.
- **The controller** has two locks, always taken in this order: `_act`, one action at a time,
  and `_io`, one refresh at a time, which is what coalesces `state()`: callers within
  `max_age` of the last read share it, so sixteen browser tabs cost the serial link one read.
  `wait_locked()` holds neither while it sleeps, so the page keeps answering while a start
  waits for the lock.
- **Caching.** The readings (enable, locked, input, refoutfreq) are re-read every `max_age`
  (0.5 s by default). The settings change only when someone sets them, here or at the front
  panel, so they are re-read every `SETTINGS_EVERY_S` (5 s), and every set keeps them current
  in between.
- **The page's handlers are plain `def`**: FastAPI runs them in worker threads, so a start
  that waits for the lock, or a read on the serial timeout, blocks one worker and not the
  event loop.

## 8. The simulator

`sim.py` is an MC2000B in the process, behind the transport interface. It is held to the
transcript byte for byte: `tests/test_sim.py` parses `fw-4.16.md`, replays every one of its 64
lines that holds a `<CR>`, compares the replies exactly, and fails if a line is added that
nothing replays. The one deliberate difference is `id?`, which reads `... vers 4.16
SIMULATED`, so a simulated run can never pass for hardware in a log or in the lab book.

Beyond the transcript it models what tooling has to be tested against: a PLL (spin-up, lock,
re-lock after a frequency change, coast-down), REF OUT for every mode, EXT REF IN from an
optional source with TTL thresholds (anything outside 0-5 V is recorded in `input_faults`),
verbose's unsolicited lines, and `restore` and `text` (recorded in `forbidden`). Its time is
injectable: on a `ManualClock`, which moves only when something sleeps on it, a test that
waits out deaf windows and spin-ups runs in milliseconds.

**What a simulated run proves**: which lines the driver writes, and that it never writes a
forbidden one; that it survives the deaf window as measured, injected windows, stray,
unsolicited and truncated replies, timeouts and threads; the controller's lifecycle and
caching; the front ends, end to end.

**What it does not prove.** The simulator was built from a model of the firmware, so it can
find disagreements with that model but cannot discover that the model is wrong. Everything it
assumes rather than knows is listed in `mc2000b.sim.SIM_ASSUMPTIONS`; the ones that matter
most are:

- what a standby-only set does while the blade runs (the simulator takes it with a bare
  prompt and ignores it);
- how long spin-up and lock take, and whether `locked?` clears when the blade starts. The
  controller does not rely on it: its `locked` needs REF OUT to read what a locked blade gives
  in the REF OUT mode, and `wait_locked()` wants that held for 0.5 s;
- what `refoutfreq?` reads while the blade runs, in each REF OUT mode;
- what an EXT mode does with no reference, a bad one, or one out of the ring's range;
- what the firmware does to freq, ref and output when the blade or the ring changes;
- the deaf window's exact length (90 ms here), which sets open it besides the four measured,
  and what becomes of bytes that arrive in it;
- the format of verbose's messages;
- what the firmware answers to the probe `#`, and to a partial line the probe completes;
- replies that come at once (the hardware takes 15-30 ms).

The spin in `tests/test_hardware.py` prints the measurements that settle the second and third.

## 9. Finding the chopper without opening a port

VID 0403, PID 6001 is the most common USB-serial chip there is: on its own it would match any
FTDI cable on the rig. The USB product string, "MC2000 Optical Chopper", is what identifies the
chopper. Sending `id?` to every port instead would mean writing to whatever instrument
happens to be on each one.

On Windows, `ports.py` asks SetupAPI for the present Ports-class devices. The FTDI driver puts
each COM port on an `FTDIBUS` node whose parent is the USB device:

```
USB\VID_0403&PID_6001\1904305195-05                       the USB device: its
                                                          DEVPKEY_Device_BusReportedDeviceDesc is
                                                          "MC2000 Optical Chopper"
  FTDIBUS\VID_0403+PID_6001+1904305195-05A\0000           the COM port: its registry value
                                                          Device Parameters\PortName is "COM9"
```

The product string is read from the parent, the port name from the child, and nothing is
opened. Off Windows, pyserial's `list_ports` gives the same. `find_choppers()` never raises;
`auto` means exactly one chopper, and anything else is a reason.

## 10. The web API is unauthenticated

Any page in a browser that can reach the panel could post to `/chopper/api/start`. A plain
HTML form or a `fetch()` in no-cors mode goes out without a CORS preflight, so the app would
answer it. Every POST must therefore carry `Content-Type: application/json`: a browser
preflights a cross-origin JSON POST, and this app answers no preflight. `Sec-Fetch-Site`
other than `same-origin` or `none`, and an `Origin` that is not the app's own host, are
refused as well (403); anything that is not JSON is 415. The page and the panel's dashboard
post JSON from the same origin. `/api/connect` switches ports only from disconnected and only
to `auto`, `sim`, the configured port or one that is an MC2000B by its USB descriptor, so the
page cannot be made to probe another instrument's port or to swap the rig's chopper for the
simulator while it is connected.

## 11. The beam's ring

On a precision blade the beam goes through the inner ring (user guide §6.5: the outer ring is
there for the PLL), whatever the reference ring is. In INT-OUTER, freq is the outer ring's
frequency and the beam is chopped at a tenth of it on the MC1F10HP. `Blade.beam_ring` names
the ring (None on a dual blade, which chops two beams), STATE carries it, `describe()` and
the CLI's summary lead with the beam's rate, the page tags that ring's row, and `apply()`
notes what a change of reference ring does to the beam.

## 12. The two BNCs

**EXT REF IN**

| | |
|---|---|
| Logic | TTL/CMOS: high above 2 V, low below 0.8 V |
| Rated | 0-5 V |
| Input | 200 Ω, current limited at 25 mA |
| Outside the rating | protected, but the user guide warns that continued over- or under-voltage degrades or damages the unit |

On the rig it is driven by generator CH2. The DG822 is a 50 Ω source whose load setting
changes only what it displays, so CH2 must be a 0-5 V square at **High-Z**: that is 0-5 V
open circuit and about 0-4 V across the 200 Ω input. At a 50 Ω setting the same display puts
out 0-10 V open circuit, about 0-8 V at the input. The parent panel reserves CH2 with that
envelope (`xsphere-rigol-dg822/docs/DESIGN.md` §7: a switch-on gate, levels locked while the
output is on, and a watchdog on every read). Nothing in this repo drives the generator; the
simulator records any EXT REF IN level outside 0-5 V it is fed.

In an EXT reference mode the reference ring runs at f_ext × N / D (user guide §6.3), N and D
1-15, so EXT REF IN must lie in the ring's range × D / N: 20-1000 Hz on the MC1F10HP's inner
ring at N = D = 1. The controller notes when EXT REF IN reads 0 Hz or out of that range, and
the page refuses a CH2 frequency the blade could not follow.

**REF OUT**

| | |
|---|---|
| Logic | TTL/CMOS, 0-5 V typical |
| Source | 200 Ω, current limited at 25 mA |
| Load | at least 500 Ω: lower, and the current limit pulls the level down; continued, it degrades the output |

On the rig it goes to PicoScope 4824A input E, `ai4` in the DAQ files: 1 MΩ, so no load
problem, but never a 50 Ω terminator on that cable. Use E's ±10 V range: on ±5 V the top of the
signal clips. What REF OUT carries is the `output` setting: on the MC1F10HP, TARGET (the
synthesizer), OUTER or INNER (that ring as it chops). The rig's unit is set to INNER.

## 13. Definition of done

1. `import mc2000b` and `Chopper(...)` open nothing, on a machine without pyserial.
2. Every front end works end to end against the simulator.
3. No chopper, a port in use or an unplugged cable costs the chopper and nothing else: the
   panel starts, the CLI exits with a reason, the page shows it.
4. Nothing in the package can put `restore`, `text`, `verbose=1` or an enable other than 0
   and 1 on the wire.
5. Hardware validation is a separate, labelled event: `tools/probe.py`, then the read-only
   `tests/test_hardware.py`, then its spin, at the operator's word. Until it has happened, no
   document here claims a hardware run of the driver.
