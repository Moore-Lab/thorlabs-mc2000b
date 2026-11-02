# MC2000B firmware 4.16 — transcripts measured on the rig, 2026-11-02

Device: Thorlabs MC2000B, USB product string "MC2000 Optical Chopper", FTDI FT232R
(VID 0403, PID 6001), FTDI serial 1904305195-05, COM9. Blade index 6 (MC1F10HP).
115200 8N1, no flow control. Every byte below is exact: <CR> = 0x0D, the prompt is
">" followed by ONE SPACE (0x3E 0x20). Times are reply latencies measured from the write.

## Framing

- The device echoes the command line as received, then CR.
- A query reply is the value then CR. A set reply has nothing between echo and prompt.
- Every reply ends with "<CR>> " (CR, '>', space). That is the ONLY reliable terminator.
- An error reply embeds a '>' of its own: "Command error> CODE<CR>> ". Reading up to the first
  "> " would stop inside the error and desynchronize the next command.
- Commands are lower case and case-sensitive; no whitespace is tolerated.
- Error codes seen: CMD_NOT_DEFINED, CMD_ARG_INVALID, CMD_ARG_RANGE_ERR.

## Queries (motor in standby)

    id?<CR>THORLABS MC2000B Optical Chopper vers 4.16<CR>>
    freq?<CR>258<CR>>
    refoutfreq?<CR>0<CR>>
    blade?<CR>6<CR>>
    nharmonic?<CR>1<CR>>
    dharmonic?<CR>1<CR>>
    phase?<CR>0<CR>>
    enable?<CR>0<CR>>
    ref?<CR>1<CR>>                (blade 6: 1 = INT-INNER)
    output?<CR>2<CR>>             (blade 6: 2 = INNER)
    intensity?<CR>9<CR>>
    input?<CR>0<CR>>              (EXT REF IN frequency; CH2 off)
    verbose?<CR>0<CR>>
    locked?<CR>0<CR>>
    oncycle?<CR>50<CR>>
    bogus?<CR>Command error> CMD_NOT_DEFINED<CR>>
    Freq?<CR>Command error> CMD_NOT_DEFINED<CR>>          (case-sensitive)
     freq?<CR>Command error> CMD_NOT_DEFINED<CR>>         (leading space)
    freq? <CR>Command error> CMD_NOT_DEFINED<CR>>         (trailing space)
    <CR>Command error> CMD_NOT_DEFINED<CR>>               (empty line)

Typical latency 15-30 ms per query.

## The command list the device prints for "?"

    ?<CR>Commands:<CR><CR>?\t- Get Commands Query<CR>id?\t- Get Identification<CR>
    freq\t- Set Frequency<CR>freq?\t- Get Frequency<CR>refoutfreq?\t- Get Ref Out Frequency<CR>
    blade\t- Set Blade Type<CR>blade?\t- Get Blade Type<CR>nharmonic\t- Set Harmonic Multiplier<CR>
    nharmonic?\t- Get Harmonic Multiplier<CR>dharmonic\t- Set Harmonic Divider<CR>
    dharmonic?\t- Get Harmonic Divider<CR>phase\t- Set Phase<CR>phase?\t- Get Phase<CR>
    enable\t- Set Enable<CR>enable?\t- Get Enable<CR>ref\t- Set Reference (blade dependent argument)<CR>
    ref?\t- Get Reference (blade dependent argument)<CR>output\t- Set Ref Output (blade dependent argument)<CR>
    output?\t- Get Ref Output (blade dependent argument)<CR>intensity\t- Set Display Intensity<CR>
    intensity?\t- Get Display Intensity<CR>input?\t- Get Reference Frequency<CR>
    verbose?\t- Get Verbose<CR>verbose\t- Set Verbose<CR>locked?\t- Get Locked<CR>
    restore\t- Restore<CR>text\t- Set Language<CR>
    oncycle?\t- Get adjustable blade duty on cycle (1-50%)<CR>
    oncycle\t- Set adjustable blade duty on cycle (1-50%)<CR>>

(918 bytes in total; "\t" is a real TAB.) There is no "dir" command in this firmware.
"restore" is a FACTORY RESET and must never be sent by tooling.

## Sets and their errors (motor in standby, blade 6, ref 1 = INT-INNER)

    freq=258.5<CR>Command error> CMD_ARG_INVALID<CR>>      (integers only, despite the
    freq=258.25<CR>Command error> CMD_ARG_INVALID<CR>>      manual's 0.1 Hz resolution)
    freq=5<CR>Command error> CMD_ARG_RANGE_ERR<CR>>          (inner track: 20..1000 Hz)
    freq=1001<CR>Command error> CMD_ARG_RANGE_ERR<CR>>
    freq=99999<CR>Command error> CMD_ARG_RANGE_ERR<CR>>
    freq=abc<CR>Command error> CMD_ARG_INVALID<CR>>
    freq=<CR>Command error> CMD_ARG_INVALID<CR>>
    freq=258<CR>>                                           (accepted: empty body)
    phase=10.5<CR>Command error> CMD_ARG_INVALID<CR>>        (integers only)
    phase=361<CR>Command error> CMD_ARG_RANGE_ERR<CR>>       (0..360)
    phase=-1<CR>Command error> CMD_ARG_RANGE_ERR<CR>>
    phase=0<CR>>
    nharmonic=0<CR>Command error> CMD_ARG_RANGE_ERR<CR>>     (1..15)
    nharmonic=16<CR>Command error> CMD_ARG_RANGE_ERR<CR>>
    nharmonic=3<CR>>
    dharmonic=16<CR>Command error> CMD_ARG_RANGE_ERR<CR>>    (1..15)
    dharmonic=2<CR>>
    ref=-1<CR>Command error> CMD_ARG_RANGE_ERR<CR>>
    output=3<CR>Command error> CMD_ARG_RANGE_ERR<CR>>         (blade 6: 0..2)
    enable=2<CR>>          !!! ACCEPTED: any nonzero argument ENABLES THE MOTOR.
    enable=0<CR>>          (reply after 184 ms)

## The deaf window after a set (the hazard that let "enable=2" through)

After a set the firmware stores, it stops listening for ~75-100 ms AFTER its prompt. A command
sent in that window keeps only its first two characters and its CR:

    freq=258<CR>>                    then, immediately:
    fr<CR>Command error> CMD_NOT_DEFINED<CR>>        (we sent "freq?")
    phase=0<CR>>                     then immediately "phase?":
    ph<CR>Command error> CMD_NOT_DEFINED<CR>>
    dharmonic=1<CR>>                 then immediately "ref=4":
    re<CR>Command error> CMD_NOT_DEFINED<CR>>

Measured with no-op sets, delay from the set's prompt to the next "id?":

    phase=0      0, 25, 50, 75 ms -> TRUNCATED ("id<CR>Command error> CMD_NOT_DEFINED")
    phase=0      100 ms and more  -> intact
    intensity=9  0 ms and more    -> intact (display intensity is not stored the same way)

Seen after: freq, phase, nharmonic (sometimes), dharmonic. Not after: intensity.

## Lock flag

    enable=0  (motor had been running ~1 min at 258 Hz INT-INNER)
    enable?<CR>0<CR>>
    locked?<CR>1<CR>>        locked? still reads 1 right after the stop: it is stale in standby.
    refoutfreq?<CR>0<CR>>

## Initial settings of this unit (to restore after any test)

    blade 6, freq 258, phase 0, nharmonic 1, dharmonic 1, ref 1 (INT-INNER), output 2 (INNER),
    intensity 9, verbose 0, oncycle 50, enable 0.
