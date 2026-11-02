"""mc2000b.transport: port settings, error messages, both backends.

Nothing here opens a real port except test_hardware_id, and only when
MC2000B_PORT names the chopper's port. It sends ``id?`` and nothing else.
"""
import ctypes
import errno
import os
import sys
import time
import types

import pytest

from mc2000b import transport
from mc2000b.errors import TransportError
from mc2000b.transport import (COMMTIMEOUTS, DCB, Win32Transport, comm_timeouts,
                               configure_dcb, open_transport, win32_error)

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows serial API")
MAXDWORD = 0xFFFFFFFF
IN_USE = ("COM9 is in use by another program: if that is the DAQ panel, press disconnect on its "
          "Chopper tab (the blade carries on as it is); else close the other program (Thorlabs' "
          "own software?)")


# ------------------------------------------------------------ struct layout

def test_struct_sizes_match_winbase():
    assert ctypes.sizeof(DCB) == 28
    assert ctypes.sizeof(COMMTIMEOUTS) == 20


def _flags(dcb):
    return int.from_bytes(bytes(dcb)[8:12], "little")


def test_dcb_bitfields_sit_where_winbase_puts_them():
    dcb = DCB()
    dcb.fBinary = 1
    assert _flags(dcb) == 0x1
    dcb.fBinary = 0
    dcb.fDtrControl = 1
    assert _flags(dcb) == 0x10
    dcb.fDtrControl = 0
    dcb.fRtsControl = 1
    assert _flags(dcb) == 0x1000
    dcb.fRtsControl = 0
    dcb.fAbortOnError = 1
    assert _flags(dcb) == 0x4000
    raw = bytes(DCB(ByteSize=8, Parity=2, StopBits=1))
    assert raw[18:21] == bytes([8, 2, 1])


def test_configure_dcb_overrides_everything_getcommstate_left():
    dcb = DCB.from_buffer_copy(b"\xff" * ctypes.sizeof(DCB))
    configure_dcb(dcb, 115200)
    assert dcb.DCBlength == 28
    assert dcb.BaudRate == 115200
    assert (dcb.ByteSize, dcb.Parity, dcb.StopBits) == (8, 0, 0)
    assert dcb.fBinary == 1
    for field in ("fParity", "fOutxCtsFlow", "fOutxDsrFlow", "fDtrControl", "fDsrSensitivity",
                  "fOutX", "fInX", "fErrorChar", "fNull", "fRtsControl", "fAbortOnError"):
        assert getattr(dcb, field) == 0, field
    assert (dcb.XonChar, dcb.XoffChar) == (b"\x11", b"\x13")
    # Only fBinary among the defined flags, whatever the reserved bits hold.
    assert _flags(dcb) & 0x7FFF == 0x1


def test_read_timeouts_use_the_documented_first_byte_combination():
    t = comm_timeouts(0.25)
    assert (t.ReadIntervalTimeout, t.ReadTotalTimeoutMultiplier,
            t.ReadTotalTimeoutConstant) == (MAXDWORD, MAXDWORD, 250)
    assert t.WriteTotalTimeoutConstant == 1000
    assert comm_timeouts(0.0001).ReadTotalTimeoutConstant == 1
    assert comm_timeouts(1e9).ReadTotalTimeoutConstant == MAXDWORD - 1


def test_zero_read_timeout_returns_at_once():
    for timeout in (0, -1):
        t = comm_timeouts(timeout)
        assert (t.ReadIntervalTimeout, t.ReadTotalTimeoutMultiplier,
                t.ReadTotalTimeoutConstant) == (MAXDWORD, 0, 0)


# ------------------------------------------------------------ error messages

def test_win32_error_messages():
    assert str(win32_error("COM9", 2, "open")) == \
        "COM9 does not exist (is the chopper plugged in and powered?)"
    assert "does not exist" in str(win32_error("COM9", 3, "open"))
    assert str(win32_error("COM9", 5, "open")) == IN_USE
    for code in (22, 31, 1167):
        msg = str(win32_error("COM9", code, "read"))
        assert "the chopper stopped answering (unplugged or powered off?)" in msg
    assert "stopped answering" in str(win32_error("COM9", 5, "read"))
    assert "Windows error 87" in str(win32_error("COM9", 87, "SetCommState"))


def test_port_names_are_normalised():
    assert transport._port_name("com9") == "COM9"
    assert transport._port_name(r"\\.\COM12") == "COM12"
    assert transport._port_name("/dev/ttyUSB0") == "/dev/ttyUSB0"
    with pytest.raises(TransportError, match="no serial port"):
        transport._port_name("  ")


# ------------------------------------------------------------ Win32, faked

class FakeKernel32:
    """kernel32 as the backend calls it; ``rx`` is what the chopper has sent."""

    def __init__(self, open_error=0):
        self.open_error = open_error
        self.error = 0
        self.rx = bytearray()
        self.tx = bytearray()
        self.path = None
        self.share = None
        self.dcb = None
        self.timeouts = []
        self.purges = []
        self.closed = 0
        self.short_write = False
        self.read_fails = []

    def last_error(self):
        return self.error

    def CreateFileW(self, path, access, share, sec, disposition, flags, template):
        self.path, self.share = path, share
        if self.open_error:
            self.error = self.open_error
            return transport._INVALID_HANDLE
        return 0x7FFF00001234

    def SetupComm(self, h, rx, tx):
        assert h == 0x7FFF00001234
        return 1

    def GetCommState(self, h, ref):
        ctypes.memmove(ctypes.addressof(ref._obj), b"\xff" * ctypes.sizeof(DCB), ctypes.sizeof(DCB))
        return 1

    def SetCommState(self, h, ref):
        self.dcb = DCB.from_buffer_copy(bytes(ref._obj))
        return 1

    def SetCommTimeouts(self, h, ref):
        t = ref._obj
        self.timeouts.append((t.ReadIntervalTimeout, t.ReadTotalTimeoutMultiplier,
                              t.ReadTotalTimeoutConstant))
        return 1

    def PurgeComm(self, h, flags):
        self.purges.append(flags)
        if flags & 0x8:
            self.rx.clear()
        return 1

    def ClearCommError(self, h, errors, stat):
        stat._obj.cbInQue = len(self.rx)
        return 1

    def ReadFile(self, h, buf, n, nread, overlapped):
        if self.read_fails:
            self.error = self.read_fails.pop(0)
            return 0
        data = bytes(self.rx[:n])
        del self.rx[:n]
        ctypes.memmove(buf, data, len(data))
        nread._obj.value = len(data)
        return 1

    def WriteFile(self, h, data, n, written, overlapped):
        self.tx += data[:n]
        written._obj.value = n - 1 if self.short_write else n
        return 1

    def CloseHandle(self, h):
        self.closed += 1
        return 1


def test_win32_open_configures_the_port():
    api = FakeKernel32()
    t = Win32Transport("com12", api=api)
    assert (t.name, t.backend) == ("COM12", "win32")
    assert api.path == r"\\.\COM12"
    assert api.share == 0
    assert api.dcb.BaudRate == 115200 and api.dcb.fDtrControl == 0 and api.dcb.fRtsControl == 0
    assert api.purges and api.purges[-1] & 0x8
    t.close()


def test_win32_read_write_and_reset():
    api = FakeKernel32()
    t = Win32Transport("COM9", api=api)
    t.write(b"id?\r")
    assert bytes(api.tx) == b"id?\r"
    api.rx += b"id?\rTHORLABS MC2000B Optical Chopper vers 4.16\r> "
    assert t.read(0.5) == b"id?\rTHORLABS MC2000B Optical Chopper vers 4.16\r> "
    assert api.timeouts[-1] == (MAXDWORD, MAXDWORD, 500)
    assert t.read(0.5) == b""
    calls = len(api.timeouts)
    t.read(0.5)
    assert len(api.timeouts) == calls, "an unchanged timeout must not be re-applied"
    api.rx += b"stale"
    t.reset_input()
    assert t.read(0) == b""
    t.close()


def test_win32_open_errors():
    with pytest.raises(TransportError, match="COM9 does not exist"):
        Win32Transport("COM9", api=FakeKernel32(open_error=2))
    with pytest.raises(TransportError, match="in use by another program"):
        Win32Transport("COM9", api=FakeKernel32(open_error=5))


def test_win32_unplugged_and_line_errors():
    api = FakeKernel32()
    t = Win32Transport("COM9", api=api)
    api.read_fails = [995]
    api.rx += b"ok"
    assert t.read(0.1) == b"ok", "a line error is cleared and the read retried once"
    api.read_fails = [31]
    with pytest.raises(TransportError, match="stopped answering"):
        t.read(0.1)
    api.short_write = True
    with pytest.raises(TransportError, match="write timed out"):
        t.write(b"id?\r")
    t.close()


def test_win32_close_is_idempotent_and_final():
    api = FakeKernel32()
    t = Win32Transport("COM9", api=api)
    t.close()
    t.close()
    assert api.closed == 1
    with pytest.raises(TransportError, match="closed"):
        t.read(0.1)


def test_missing_port_says_it_does_not_exist(monkeypatch):
    # Through open_transport's own choice of backend, but onto a fake kernel32:
    # the suite opens no port, not even one that should not exist.
    monkeypatch.setitem(sys.modules, "serial", None)
    monkeypatch.setattr(transport, "_WINDOWS", True)
    monkeypatch.setattr(transport, "_k32", lambda: FakeKernel32(open_error=2))
    with pytest.raises(TransportError, match="COM250 does not exist"):
        open_transport("COM250")
    with pytest.raises(TransportError, match="COM250 does not exist"):
        open_transport("COM250", backend="win32")


# ------------------------------------------------------------ backend choice

def test_no_backend_says_install_pyserial(monkeypatch):
    monkeypatch.setitem(sys.modules, "serial", None)
    monkeypatch.setattr(transport, "_WINDOWS", False)
    with pytest.raises(TransportError, match="install pyserial"):
        open_transport("/dev/ttyUSB0")
    with pytest.raises(TransportError, match="pyserial is not installed"):
        open_transport("COM9", backend="pyserial")
    with pytest.raises(TransportError, match="unknown serial backend"):
        open_transport("COM9", backend="ftdi")


def test_a_module_called_serial_that_is_not_pyserial_is_ignored(monkeypatch):
    monkeypatch.setitem(sys.modules, "serial", types.ModuleType("serial"))
    assert transport._import_pyserial() is None


# ------------------------------------------------------------ pyserial, faked

def fake_pyserial(open_error=None):
    """A stand-in for pyserial; ``open_error(mod)`` builds what open() raises."""
    mod = types.ModuleType("serial")

    class SerialException(OSError):
        pass

    class SerialTimeoutException(SerialException):
        pass

    class Serial:
        instances = []

        def __init__(self):
            self.is_open = False
            self.rx = bytearray()
            self.tx = bytearray()
            self.log = []
            self.gone = False
            self.timeout_sets = 0
            self._timeout = None
            Serial.instances.append(self)

        def __setattr__(self, key, value):
            if key in ("dtr", "rts") and self.__dict__.get("is_open"):
                raise AssertionError(f"{key} set after open")
            object.__setattr__(self, key, value)

        @property
        def timeout(self):
            return self._timeout

        @timeout.setter
        def timeout(self, value):
            self.timeout_sets += 1
            self._timeout = value

        def open(self):
            if open_error is not None:
                raise open_error(mod)
            self.is_open = True
            self.log.append(("open", self.dtr, self.rts))

        @property
        def in_waiting(self):
            if self.gone:
                raise SerialException("ClearCommError failed (OSError(22, 'The device does not "
                                      "recognize the command.', None, 22))")
            return len(self.rx)

        def read(self, n):
            data = bytes(self.rx[:n])
            del self.rx[:n]
            return data

        def write(self, data):
            if self.gone:
                raise SerialTimeoutException("Write timeout")
            self.tx += data
            return len(data)

        def reset_input_buffer(self):
            self.rx.clear()
            self.log.append("reset_input_buffer")

        def close(self):
            self.is_open = False
            self.log.append("close")

    mod.Serial = Serial
    mod.SerialException = SerialException
    mod.SerialTimeoutException = SerialTimeoutException
    return mod


def test_pyserial_is_preferred_and_configured(monkeypatch):
    mod = fake_pyserial()
    monkeypatch.setitem(sys.modules, "serial", mod)
    t = open_transport("com9")
    s = mod.Serial.instances[-1]
    assert (t.name, t.backend) == ("COM9", "pyserial")
    assert s.port == "COM9"
    assert (s.baudrate, s.bytesize, s.parity, s.stopbits) == (115200, 8, "N", 1)
    assert (s.xonxoff, s.rtscts, s.dsrdtr) == (False, False, False)
    assert s.write_timeout == transport.WRITE_TIMEOUT_S
    assert s.log[0] == ("open", False, False), "DTR and RTS must be off before the port opens"
    assert "reset_input_buffer" in s.log
    t.close()
    t.close()
    assert s.log.count("close") == 1


def test_pyserial_read_returns_what_is_buffered(monkeypatch):
    mod = fake_pyserial()
    monkeypatch.setitem(sys.modules, "serial", mod)
    t = open_transport("COM9", backend="pyserial")
    s = mod.Serial.instances[-1]
    t.write(b"id?\r")
    assert bytes(s.tx) == b"id?\r"
    s.rx += b"id?\r4.16\r> "
    assert t.read(0.5) == b"id?\r4.16\r> "
    started = time.monotonic()
    assert t.read(0.05) == b"" and time.monotonic() - started >= 0.05
    assert t.read(0.03) == b""
    # Set once, before the port opened: the driver's shrinking deadlines must
    # not re-apply the port configuration on every read.
    assert s.timeout == transport.PYSERIAL_POLL_S and s.timeout_sets == 1
    s.rx += b"junk"
    t.reset_input()
    assert t.read(0) == b""
    t.close()


def test_pyserial_unplugged(monkeypatch):
    mod = fake_pyserial()
    monkeypatch.setitem(sys.modules, "serial", mod)
    t = open_transport("COM9")
    mod.Serial.instances[-1].gone = True
    with pytest.raises(TransportError, match="stopped answering"):
        t.read(0.1)
    with pytest.raises(TransportError, match="stopped answering.*write timed out"):
        t.write(b"id?\r")
    t.close()


@pytest.mark.parametrize("exc, expected", [
    ("could not open port 'COM9': FileNotFoundError(2, 'The system cannot find the file "
     "specified.', None, 2)", "COM9 does not exist (is the chopper plugged in and powered?)"),
    ("could not open port 'COM9': PermissionError(13, 'Access is denied.', None, 5)",
     IN_USE),
])
def test_pyserial_windows_open_errors(monkeypatch, exc, expected):
    monkeypatch.setitem(sys.modules, "serial",
                        fake_pyserial(open_error=lambda mod: mod.SerialException(exc)))
    with pytest.raises(TransportError) as info:
        open_transport("COM9")
    assert str(info.value) == expected


@pytest.mark.parametrize("code, expected", [
    (errno.ENOENT, "does not exist"),
    (errno.EBUSY, "in use by another program"),
    (errno.EACCES, "dialout"),
])
def test_pyserial_posix_open_errors(monkeypatch, code, expected):
    def error(mod):
        return mod.SerialException(code, f"could not open port /dev/ttyUSB0: [Errno {code}]")
    monkeypatch.setitem(sys.modules, "serial", fake_pyserial(open_error=error))
    with pytest.raises(TransportError, match=expected):
        open_transport("/dev/ttyUSB0")


# ------------------------------------------------------------ hardware

@pytest.mark.skipif(not os.environ.get("MC2000B_PORT"), reason="set MC2000B_PORT=COMn")
def test_hardware_id():
    port = os.environ["MC2000B_PORT"]
    backend = "win32" if sys.platform == "win32" else "auto"
    with open_transport(port, backend=backend) as t:
        t.write(b"id?\r")
        reply = b""
        deadline = time.monotonic() + 2.0
        while not reply.endswith(b"\r> ") and time.monotonic() < deadline:
            reply += t.read(0.2)
    assert reply.startswith(b"id?\rTHORLABS MC2000B Optical Chopper"), reply
    assert reply.endswith(b"\r> ")
