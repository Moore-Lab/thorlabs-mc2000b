"""The byte pipe to one MC2000B: open a serial port, write, read, close.

Nothing here knows the chopper's protocol. The driver (mc2000b.driver) frames
commands, reads up to the ``b"\\r> "`` prompt and serialises every exchange;
this module only moves bytes and turns every operating-system failure into a
:class:`~mc2000b.errors.TransportError` whose text an operator can act on.

Two backends, chosen by :func:`open_transport`:

``pyserial``
    Used whenever ``import serial`` works. pyserial is optional: the rig PC
    does not have it, and nothing here requires it.
``win32``
    ctypes over kernel32 (CreateFileW / ReadFile / WriteFile on ``\\\\.\\COMn``),
    so the driver runs on a stock Windows Python with no extra package.

Both open the port at 115200 8N1 with no flow control and DTR and RTS
de-asserted, the settings the firmware 4.16 transcripts were measured with
(docs/transcripts/fw-4.16.md).

Use it::

    from mc2000b.transport import open_transport
    t = open_transport("COM9")
    t.write(b"id?\\r")
    reply = b""
    while not reply.endswith(b"\\r> "):
        chunk = t.read(1.0)
        if not chunk:
            break
        reply += chunk
    t.close()

``read`` returns as soon as at least one byte is buffered, so the caller's loop
sees a reply the moment it completes rather than at the end of a fixed wait.
"""

from __future__ import annotations

import ctypes
import errno
import logging
import re
import sys
import time
from typing import Optional

from .errors import TransportError

log = logging.getLogger(__name__)

WRITE_TIMEOUT_S = 1.0
_BUFFER_BYTES = 4096

# pyserial's read timeout, set once. On Windows every assignment to it
# re-applies the whole port configuration, and the driver asks for a deadline
# that shrinks with every read, so read() waits in steps of this instead.
PYSERIAL_POLL_S = 0.02

_WINDOWS = sys.platform == "win32"


class Transport:
    """A byte pipe to one chopper. Not thread-safe: the driver serialises.

    ``name`` is the port as the operator knows it ("COM9", or "SIM" for the
    simulator); ``backend`` is "win32", "pyserial" or "sim".
    """

    name: str = ""
    backend: str = ""

    def write(self, data: bytes) -> None:
        raise NotImplementedError

    def read(self, timeout: float) -> bytes:
        """Bytes as soon as at least one is available, or b"" after ``timeout`` s."""
        raise NotImplementedError

    def reset_input(self) -> None:
        """Discard anything received and not yet read."""
        raise NotImplementedError

    def close(self) -> None:
        """Release the port. Safe to call more than once."""
        raise NotImplementedError

    def __enter__(self) -> "Transport":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name} ({self.backend})>"


def open_transport(port: str, *, baudrate: int = 115200,
                   backend: str = "auto") -> Transport:
    """Open ``port`` (e.g. "COM9") and return a :class:`Transport`.

    ``backend`` "auto" takes pyserial when it is importable, else the Win32
    backend on Windows. "win32" or "pyserial" force one. Raises
    :class:`TransportError` with a message meant for the operator.
    """
    name = _port_name(port)
    if backend not in ("auto", "pyserial", "win32"):
        raise TransportError(f"unknown serial backend {backend!r} (auto, pyserial or win32)")
    if backend in ("auto", "pyserial"):
        serial = _import_pyserial()
        if serial is not None:
            return PySerialTransport(name, serial, baudrate=baudrate)
        if backend == "pyserial":
            raise TransportError("pyserial is not installed (pip install pyserial)")
    if _WINDOWS:
        return Win32Transport(name, baudrate=baudrate)
    if backend == "win32":
        raise TransportError("the win32 serial backend works only on Windows")
    raise TransportError("no serial backend on this platform: install pyserial "
                         "(pip install pyserial)")


def _port_name(port: str) -> str:
    r"""Normalise com9, COM9 and \\.\COM9 to "COM9"; other names pass through."""
    text = (port or "").strip()
    if not text:
        raise TransportError("no serial port given (e.g. COM9)")
    m = re.fullmatch(r"(?:\\\\\.\\)?(com\d+)", text, re.IGNORECASE)
    return m.group(1).upper() if m else text


def _import_pyserial():
    try:
        import serial
    except ImportError:
        return None
    # A stray module or folder called "serial" (there is an unrelated PyPI
    # package of that name) would otherwise fail much later, on first use.
    if not hasattr(serial, "Serial") or not hasattr(serial, "SerialException"):
        log.warning("a module named 'serial' was found but it is not pyserial; ignoring it")
        return None
    return serial


def _not_found(name: str) -> TransportError:
    return TransportError(f"{name} does not exist (is the chopper plugged in and powered?)")


def _in_use(name: str) -> TransportError:
    return TransportError(f"{name} is in use by another program: if that is the DAQ panel, "
                          f"press disconnect on its Chopper tab (the blade carries on as it "
                          f"is); else close the other program (Thorlabs' own software?)")


def _gone(name: str, detail: str = "") -> TransportError:
    tail = f" [{detail}]" if detail else ""
    return TransportError(f"{name}: the chopper stopped answering "
                          f"(unplugged or powered off?){tail}")


# --------------------------------------------------------------------- Win32

# Fixed-width types rather than ctypes.wintypes, so the structures (and the
# tests that inspect them) exist on any platform.
_DWORD = ctypes.c_uint32
_WORD = ctypes.c_uint16
_BYTE = ctypes.c_uint8
_BOOL = ctypes.c_int
_HANDLE = ctypes.c_void_p

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_MAXDWORD = 0xFFFFFFFF
_INVALID_HANDLE = ctypes.c_void_p(-1).value

_PURGE_TXABORT = 0x0001
_PURGE_RXABORT = 0x0002
_PURGE_TXCLEAR = 0x0004
_PURGE_RXCLEAR = 0x0008

_NOPARITY = 0
_ONESTOPBIT = 0
_DTR_CONTROL_DISABLE = 0
_RTS_CONTROL_DISABLE = 0
_XON = 0x11
_XOFF = 0x13

_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3
_ERROR_ACCESS_DENIED = 5
_ERROR_OPERATION_ABORTED = 995
# What a read, write or state call returns once the FTDI device has gone:
# ERROR_BAD_COMMAND, ERROR_GEN_FAILURE, ERROR_NO_SUCH_DEVICE,
# ERROR_DEVICE_NOT_CONNECTED.
_DEVICE_GONE = (22, 31, 433, 1167)


class DCB(ctypes.Structure):
    """winbase.h DCB, 28 bytes. The bitfields share one DWORD in this order."""

    _fields_ = [
        ("DCBlength", _DWORD),
        ("BaudRate", _DWORD),
        ("fBinary", _DWORD, 1),
        ("fParity", _DWORD, 1),
        ("fOutxCtsFlow", _DWORD, 1),
        ("fOutxDsrFlow", _DWORD, 1),
        ("fDtrControl", _DWORD, 2),
        ("fDsrSensitivity", _DWORD, 1),
        ("fTXContinueOnXoff", _DWORD, 1),
        ("fOutX", _DWORD, 1),
        ("fInX", _DWORD, 1),
        ("fErrorChar", _DWORD, 1),
        ("fNull", _DWORD, 1),
        ("fRtsControl", _DWORD, 2),
        ("fAbortOnError", _DWORD, 1),
        ("fDummy2", _DWORD, 17),
        ("wReserved", _WORD),
        ("XonLim", _WORD),
        ("XoffLim", _WORD),
        ("ByteSize", _BYTE),
        ("Parity", _BYTE),
        ("StopBits", _BYTE),
        ("XonChar", ctypes.c_char),
        ("XoffChar", ctypes.c_char),
        ("ErrorChar", ctypes.c_char),
        ("EofChar", ctypes.c_char),
        ("EvtChar", ctypes.c_char),
        ("wReserved1", _WORD),
    ]


class COMMTIMEOUTS(ctypes.Structure):
    _fields_ = [
        ("ReadIntervalTimeout", _DWORD),
        ("ReadTotalTimeoutMultiplier", _DWORD),
        ("ReadTotalTimeoutConstant", _DWORD),
        ("WriteTotalTimeoutMultiplier", _DWORD),
        ("WriteTotalTimeoutConstant", _DWORD),
    ]


class COMSTAT(ctypes.Structure):
    _fields_ = [
        ("flags", _DWORD),
        ("cbInQue", _DWORD),
        ("cbOutQue", _DWORD),
    ]


def configure_dcb(dcb: DCB, baudrate: int) -> DCB:
    """Set ``dcb`` (as GetCommState filled it) to ``baudrate`` 8N1, no flow control."""
    dcb.DCBlength = ctypes.sizeof(DCB)
    dcb.BaudRate = baudrate
    dcb.fBinary = 1
    dcb.fParity = 0
    dcb.fOutxCtsFlow = 0
    dcb.fOutxDsrFlow = 0
    dcb.fDtrControl = _DTR_CONTROL_DISABLE
    dcb.fDsrSensitivity = 0
    dcb.fTXContinueOnXoff = 0
    dcb.fOutX = 0
    dcb.fInX = 0
    dcb.fErrorChar = 0
    # fNull would silently drop 0x00 bytes from the reply stream.
    dcb.fNull = 0
    dcb.fRtsControl = _RTS_CONTROL_DISABLE
    # With fAbortOnError a single framing error would fail every later read
    # until ClearCommError; the driver's echo check catches garbled bytes.
    dcb.fAbortOnError = 0
    dcb.ByteSize = 8
    dcb.Parity = _NOPARITY
    dcb.StopBits = _ONESTOPBIT
    # SetCommState refuses a DCB whose XonChar equals its XoffChar, and some
    # drivers hand back zeros for both, so set them even with XON/XOFF off.
    dcb.XonChar = bytes([_XON])
    dcb.XoffChar = bytes([_XOFF])
    return dcb


def comm_timeouts(read_timeout: float, write_timeout: float = WRITE_TIMEOUT_S) -> COMMTIMEOUTS:
    """COMMTIMEOUTS for "return what is buffered, else wait up to T for the first byte".

    That is the documented MAXDWORD / MAXDWORD / T combination, valid only for
    0 < T < MAXDWORD ms; T <= 0 becomes MAXDWORD / 0 / 0, "return at once".
    """
    t = COMMTIMEOUTS()
    if read_timeout <= 0:
        t.ReadIntervalTimeout = _MAXDWORD
        t.ReadTotalTimeoutMultiplier = 0
        t.ReadTotalTimeoutConstant = 0
    else:
        t.ReadIntervalTimeout = _MAXDWORD
        t.ReadTotalTimeoutMultiplier = _MAXDWORD
        t.ReadTotalTimeoutConstant = min(max(1, round(read_timeout * 1000)), _MAXDWORD - 1)
    t.WriteTotalTimeoutMultiplier = 0
    t.WriteTotalTimeoutConstant = max(1, round(write_timeout * 1000))
    return t


def win32_error(name: str, code: int, action: str) -> TransportError:
    """The operator's message for Windows error ``code`` during ``action``.

    ``action`` "open" reads ERROR_ACCESS_DENIED as "in use": for a COM port
    that is what it means, since the port is always opened exclusively.
    """
    if code in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
        return _not_found(name)
    if action == "open" and code == _ERROR_ACCESS_DENIED:
        return _in_use(name)
    if code in _DEVICE_GONE or code == _ERROR_ACCESS_DENIED:
        return _gone(name, f"Windows error {code}")
    try:
        text = ctypes.FormatError(code).strip()
    except (AttributeError, OSError):
        text = ""
    return TransportError(f"{name}: {action} failed (Windows error {code}"
                          f"{': ' + text if text else ''})")


class _Kernel32:
    """The kernel32 calls this backend uses, with argtypes declared on each.

    HANDLE is pointer-sized: without explicit restype/argtypes ctypes would pass
    and return it as a 32-bit int and truncate it on 64-bit Python.
    """

    def __init__(self) -> None:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        p = ctypes.POINTER

        def bind(fn_name, restype, *argtypes):
            fn = getattr(k, fn_name)
            fn.restype = restype
            fn.argtypes = argtypes
            setattr(self, fn_name, fn)

        bind("CreateFileW", _HANDLE, ctypes.c_wchar_p, _DWORD, _DWORD, ctypes.c_void_p,
             _DWORD, _DWORD, _HANDLE)
        bind("SetupComm", _BOOL, _HANDLE, _DWORD, _DWORD)
        bind("GetCommState", _BOOL, _HANDLE, p(DCB))
        bind("SetCommState", _BOOL, _HANDLE, p(DCB))
        bind("SetCommTimeouts", _BOOL, _HANDLE, p(COMMTIMEOUTS))
        bind("PurgeComm", _BOOL, _HANDLE, _DWORD)
        bind("ClearCommError", _BOOL, _HANDLE, p(_DWORD), p(COMSTAT))
        bind("ReadFile", _BOOL, _HANDLE, ctypes.c_void_p, _DWORD, p(_DWORD), ctypes.c_void_p)
        bind("WriteFile", _BOOL, _HANDLE, ctypes.c_char_p, _DWORD, p(_DWORD), ctypes.c_void_p)
        bind("CloseHandle", _BOOL, _HANDLE)
        self.last_error = ctypes.get_last_error


_kernel32: Optional[_Kernel32] = None


def _k32() -> _Kernel32:
    global _kernel32
    if _kernel32 is None:
        _kernel32 = _Kernel32()
    return _kernel32


class Win32Transport(Transport):
    """A COM port through kernel32. ``api`` replaces kernel32 in tests."""

    backend = "win32"

    def __init__(self, port: str, *, baudrate: int = 115200, api=None) -> None:
        self._handle: Optional[int] = None
        self.name = _port_name(port)
        self._api = api if api is not None else _k32()
        self._read_ms: Optional[int] = None
        # \\.\ is required from COM10 up and harmless below it.
        path = self.name if self.name.startswith("\\\\.\\") else "\\\\.\\" + self.name
        a = self._api
        handle = a.CreateFileW(path, _GENERIC_READ | _GENERIC_WRITE, 0, None,
                               _OPEN_EXISTING, 0, None)
        if handle is None or handle == _INVALID_HANDLE:
            raise win32_error(self.name, a.last_error(), "open")
        self._handle = handle
        try:
            self._check(a.SetupComm(handle, _BUFFER_BYTES, _BUFFER_BYTES), "SetupComm")
            dcb = DCB()
            dcb.DCBlength = ctypes.sizeof(DCB)
            self._check(a.GetCommState(handle, ctypes.byref(dcb)), "GetCommState")
            configure_dcb(dcb, baudrate)
            self._check(a.SetCommState(handle, ctypes.byref(dcb)), f"setting {baudrate} 8N1")
            self._set_read_timeout(0.0)
            self._clear_errors()
            self._check(a.PurgeComm(handle, _PURGE_RXABORT | _PURGE_RXCLEAR
                                    | _PURGE_TXABORT | _PURGE_TXCLEAR), "PurgeComm")
        except BaseException:
            self.close()
            raise
        log.debug("opened %s (win32, %d 8N1)", self.name, baudrate)

    def _check(self, ok, action: str) -> None:
        if not ok:
            raise win32_error(self.name, self._api.last_error(), action)

    def _require_open(self) -> int:
        if self._handle is None:
            raise TransportError(f"{self.name} is closed")
        return self._handle

    def _set_read_timeout(self, timeout: float) -> None:
        t = comm_timeouts(timeout)
        if t.ReadTotalTimeoutConstant == self._read_ms:
            return
        self._check(self._api.SetCommTimeouts(self._require_open(), ctypes.byref(t)),
                    "SetCommTimeouts")
        self._read_ms = t.ReadTotalTimeoutConstant

    def _clear_errors(self) -> int:
        """ClearCommError; returns the number of bytes waiting."""
        errors = _DWORD(0)
        stat = COMSTAT()
        self._check(self._api.ClearCommError(self._require_open(), ctypes.byref(errors),
                                             ctypes.byref(stat)), "ClearCommError")
        if errors.value:
            log.debug("%s: cleared line errors 0x%x", self.name, errors.value)
        return stat.cbInQue

    def write(self, data: bytes) -> None:
        handle = self._require_open()
        data = bytes(data)
        written = _DWORD(0)
        if not self._api.WriteFile(handle, data, len(data), ctypes.byref(written), None):
            raise win32_error(self.name, self._api.last_error(), "write")
        if written.value != len(data):
            raise _gone(self.name, f"write timed out after {written.value} of {len(data)} bytes")

    def read(self, timeout: float) -> bytes:
        handle = self._require_open()
        self._set_read_timeout(timeout)
        buf = ctypes.create_string_buffer(_BUFFER_BYTES)
        got = _DWORD(0)
        if not self._api.ReadFile(handle, buf, _BUFFER_BYTES, ctypes.byref(got), None):
            code = self._api.last_error()
            if code != _ERROR_OPERATION_ABORTED:
                raise win32_error(self.name, code, "read")
            # A line error aborts I/O until it is cleared; clear it and read once more.
            self._clear_errors()
            if not self._api.ReadFile(handle, buf, _BUFFER_BYTES, ctypes.byref(got), None):
                raise win32_error(self.name, self._api.last_error(), "read")
        return buf.raw[:got.value]

    def reset_input(self) -> None:
        handle = self._require_open()
        self._clear_errors()
        self._check(self._api.PurgeComm(handle, _PURGE_RXABORT | _PURGE_RXCLEAR), "PurgeComm")

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None:
            self._api.CloseHandle(handle)
            log.debug("closed %s", self.name)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


# ------------------------------------------------------------------ pyserial

class PySerialTransport(Transport):
    """A serial port through pyserial (``serial`` is the imported module)."""

    backend = "pyserial"

    def __init__(self, port: str, serial, *, baudrate: int = 115200) -> None:
        self.name = _port_name(port)
        self._serial = serial
        s = serial.Serial()
        s.port = self.name
        s.baudrate = baudrate
        s.bytesize = 8
        s.parity = "N"
        s.stopbits = 1
        s.xonxoff = False
        s.rtscts = False
        s.dsrdtr = False
        s.timeout = PYSERIAL_POLL_S
        s.write_timeout = WRITE_TIMEOUT_S
        # Set before open() so the lines are never asserted, not asserted and
        # then dropped: pyserial applies these states as it opens the port.
        s.dtr = False
        s.rts = False
        if sys.platform != "win32":
            # POSIX ports are shareable unless locked; Windows is always exclusive
            # and pyserial's win32 backend does not take the flag.
            s.exclusive = True
        try:
            s.open()
        except (serial.SerialException, OSError, ValueError) as exc:
            raise self._open_error(exc) from None
        self._port = s
        try:
            s.reset_input_buffer()
        except (serial.SerialException, OSError) as exc:
            self.close()
            raise _gone(self.name, str(exc)) from None
        log.debug("opened %s (pyserial, %d 8N1)", self.name, baudrate)

    def _open_error(self, exc: Exception) -> TransportError:
        text = str(exc)
        # pyserial on Windows: "could not open port 'COM9': PermissionError(13,
        # 'Access is denied.', None, 5)", the Windows code last; on POSIX the
        # exception's errno is set instead.
        m = re.search(r"None, (\d+)\)", text)
        if m:
            return win32_error(self.name, int(m.group(1)), "open")
        code = getattr(exc, "errno", None)
        if code == errno.ENOENT or "FileNotFoundError" in text:
            return _not_found(self.name)
        if code == errno.EBUSY or "PermissionError" in text:
            return _in_use(self.name)
        if code == errno.EACCES:
            return TransportError(f"{self.name}: no permission to open the port "
                                  f"(on Linux: is this user in the dialout group?)")
        return TransportError(f"{self.name}: could not open the port ({text})")

    def _require_open(self):
        port = getattr(self, "_port", None)
        if port is None:
            raise TransportError(f"{self.name} is closed")
        return port

    def write(self, data: bytes) -> None:
        s = self._require_open()
        data = bytes(data)
        try:
            n = s.write(data)
        except self._serial.SerialTimeoutException:
            raise _gone(self.name, "write timed out") from None
        except (self._serial.SerialException, OSError) as exc:
            raise _gone(self.name, str(exc)) from None
        if n is not None and n != len(data):
            raise _gone(self.name, f"wrote {n} of {len(data)} bytes")

    def read(self, timeout: float) -> bytes:
        """As Transport.read; the wait may run over ``timeout`` by up to
        PYSERIAL_POLL_S, never under it."""
        s = self._require_open()
        deadline = time.monotonic() + max(0.0, float(timeout))
        try:
            while True:
                waiting = s.in_waiting
                if waiting:
                    return bytes(s.read(waiting))
                if time.monotonic() >= deadline:
                    return b""
                data = s.read(1)
                if data:
                    waiting = s.in_waiting
                    if waiting:
                        data += s.read(waiting)
                    return bytes(data)
        except (self._serial.SerialException, OSError) as exc:
            raise _gone(self.name, str(exc)) from None

    def reset_input(self) -> None:
        s = self._require_open()
        try:
            s.reset_input_buffer()
        except (self._serial.SerialException, OSError) as exc:
            raise _gone(self.name, str(exc)) from None

    def close(self) -> None:
        port = getattr(self, "_port", None)
        self._port = None
        if port is not None:
            try:
                port.close()
            except Exception as exc:
                log.debug("%s: close: %s", self.name, exc)
            log.debug("closed %s", self.name)
