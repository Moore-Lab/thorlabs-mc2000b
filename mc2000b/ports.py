"""Find MC2000B choppers on USB without opening a port or sending a byte.

The chopper is an FTDI FT232R (VID 0403, PID 6001) whose USB product string is
"MC2000 Optical Chopper". 0403:6001 is the most common USB-serial chip there
is, so the vendor and product IDs alone would also match any other FTDI cable
on the rig: the product string is what identifies the chopper. Reading it
from the USB descriptor, rather than sending ``id?``, matters because probing a
port means writing to whatever instrument happens to be on it.

Windows: SetupAPI lists the present Ports-class devices; the FTDI driver puts
each COM port on an ``FTDIBUS\\VID_0403+PID_6001+<serial>A\\0000`` node whose
parent is the USB device ``USB\\VID_0403&PID_6001\\<serial>``. The product
string is that parent's DEVPKEY_Device_BusReportedDeviceDesc, and the port
name is the child's registry value ``Device Parameters\\PortName``.
Elsewhere: ``serial.tools.list_ports`` when pyserial is installed.

Run it::

    python -m mc2000b.ports
"""

from __future__ import annotations

import ctypes
import json
import logging
import re
import sys
import uuid
from typing import Dict, List, Optional

log = logging.getLogger(__name__)

FTDI_VID = 0x0403
FT232R_PID = 0x6001

_WINDOWS = sys.platform == "win32"


def find_choppers() -> List[Dict]:
    """Every chopper on USB, sorted by port. Never raises; [] when none is found.

    Each entry: {"port": "COM9", "serial": "1904305195-05",
    "description": "MC2000 Optical Chopper", "vid": 1027, "pid": 24577}.
    """
    try:
        if _WINDOWS:
            found = [c for c in map(chopper_from_record, _windows_records()) if c]
        else:
            found = _from_list_ports()
    except Exception as exc:
        log.warning("looking for choppers failed: %s", exc)
        return []
    return sorted(found, key=lambda c: _port_key(c["port"]))


def is_chopper_name(text: Optional[str]) -> bool:
    return bool(text) and text.strip().upper().startswith("MC2000")


def chopper_from_record(rec: Dict) -> Optional[Dict]:
    """A chopper entry from one Windows Ports-class device, or None if it is not one.

    ``rec``: {"instance_id": the COM node's device instance ID, "parent_id": its
    parent's, "description": the bus-reported product string, "port": PortName}.
    """
    ids = f"{rec.get('instance_id') or ''} {rec.get('parent_id') or ''}".upper()
    vid = re.search(r"VID_([0-9A-F]{4})", ids)
    pid = re.search(r"PID_([0-9A-F]{4})", ids)
    if not (vid and pid) or (int(vid.group(1), 16), int(pid.group(1), 16)) != (FTDI_VID, FT232R_PID):
        return None
    description = (rec.get("description") or "").strip()
    port = (rec.get("port") or "").strip()
    if not is_chopper_name(description) or not port:
        return None
    return {"port": port, "serial": _serial_from_ids(rec), "description": description,
            "vid": FTDI_VID, "pid": FT232R_PID}


def _serial_from_ids(rec: Dict) -> str:
    for node in (rec.get("instance_id") or "", rec.get("parent_id") or ""):
        parts = node.split("\\")
        if len(parts) == 3 and parts[0].upper() == "USB":
            # Windows makes up an instance ID with '&' in it for a device that
            # has no serial-number descriptor; that is not a serial number.
            return "" if "&" in parts[2] else parts[2]
    # FTDIBUS\VID_0403+PID_6001+<serial><channel letter>\0000
    m = re.search(r"PID_[0-9A-F]{4}\+([^\\]+?)[A-Z]?\\", rec.get("instance_id") or "",
                  re.IGNORECASE)
    return m.group(1) if m else ""


def _port_key(port: str):
    m = re.fullmatch(r"(\D*)(\d+)", port)
    return (m.group(1).upper(), int(m.group(2)), "") if m else (port.upper(), -1, port)


def _from_list_ports() -> List[Dict]:
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    found = []
    for p in list_ports.comports():
        if (p.vid, p.pid) != (FTDI_VID, FT232R_PID):
            continue
        description = next((d for d in (p.product, p.description) if is_chopper_name(d)), None)
        if description:
            found.append({"port": p.device, "serial": p.serial_number or "",
                          "description": description.strip(), "vid": p.vid, "pid": p.pid})
    return found


# --------------------------------------------------------------------- Win32

_DWORD = ctypes.c_uint32
_HANDLE = ctypes.c_void_p
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_DIGCF_PRESENT = 0x2
_CR_SUCCESS = 0
_DEVPROP_TYPE_STRING = 0x12
_PORTS_CLASS = "{4d36e978-e325-11ce-bfc1-08002be10318}"
_BUS_REPORTED_DEVICE_DESC = ("{540b947e-8b40-45bc-a8a2-6a0b894cbda2}", 4)


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", _DWORD), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_uint8 * 8)]

    @classmethod
    def parse(cls, text: str) -> "_GUID":
        return cls.from_buffer_copy(uuid.UUID(text).bytes_le)


class _SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [("cbSize", _DWORD), ("ClassGuid", _GUID), ("DevInst", _DWORD),
                ("Reserved", ctypes.c_size_t)]


class _DEVPROPKEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", _DWORD)]


def _windows_records() -> List[Dict]:
    """One record per present Ports-class device (see chopper_from_record)."""
    import winreg

    p = ctypes.POINTER
    setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
    cfgmgr = ctypes.WinDLL("cfgmgr32")
    get_class_devs = setupapi.SetupDiGetClassDevsW
    get_class_devs.restype = _HANDLE
    get_class_devs.argtypes = [p(_GUID), ctypes.c_wchar_p, ctypes.c_void_p, _DWORD]
    enum_info = setupapi.SetupDiEnumDeviceInfo
    enum_info.restype = ctypes.c_int
    enum_info.argtypes = [_HANDLE, _DWORD, p(_SP_DEVINFO_DATA)]
    destroy = setupapi.SetupDiDestroyDeviceInfoList
    destroy.restype = ctypes.c_int
    destroy.argtypes = [_HANDLE]
    get_parent = cfgmgr.CM_Get_Parent
    get_parent.restype = _DWORD
    get_parent.argtypes = [p(_DWORD), _DWORD, ctypes.c_ulong]
    get_id = cfgmgr.CM_Get_Device_IDW
    get_id.restype = _DWORD
    get_id.argtypes = [_DWORD, ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong]
    get_prop = cfgmgr.CM_Get_DevNode_PropertyW
    get_prop.restype = _DWORD
    get_prop.argtypes = [_DWORD, p(_DEVPROPKEY), p(ctypes.c_ulong), ctypes.c_void_p,
                         p(ctypes.c_ulong), ctypes.c_ulong]

    def device_id(devinst: int) -> str:
        buf = ctypes.create_unicode_buffer(512)
        return buf.value if get_id(devinst, buf, len(buf), 0) == _CR_SUCCESS else ""

    key = _DEVPROPKEY(_GUID.parse(_BUS_REPORTED_DEVICE_DESC[0]), _BUS_REPORTED_DEVICE_DESC[1])

    def bus_description(devinst: int) -> str:
        buf = ctypes.create_unicode_buffer(256)
        size = ctypes.c_ulong(ctypes.sizeof(buf))
        kind = ctypes.c_ulong(0)
        rc = get_prop(devinst, ctypes.byref(key), ctypes.byref(kind), buf, ctypes.byref(size), 0)
        return buf.value if rc == _CR_SUCCESS and kind.value == _DEVPROP_TYPE_STRING else ""

    def port_name(instance_id: str) -> str:
        path = rf"SYSTEM\CurrentControlSet\Enum\{instance_id}\Device Parameters"
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as k:
                value, _ = winreg.QueryValueEx(k, "PortName")
        except OSError:
            return ""
        return value if isinstance(value, str) else ""

    ports_class = _GUID.parse(_PORTS_CLASS)
    devs = get_class_devs(ctypes.byref(ports_class), None, None, _DIGCF_PRESENT)
    if devs is None or devs == _INVALID_HANDLE:
        raise OSError(f"SetupDiGetClassDevs failed (Windows error {ctypes.get_last_error()})")
    records = []
    try:
        index = 0
        while True:
            info = _SP_DEVINFO_DATA()
            info.cbSize = ctypes.sizeof(info)
            if not enum_info(devs, index, ctypes.byref(info)):
                break
            index += 1
            instance_id = device_id(info.DevInst)
            parent = _DWORD(0)
            has_parent = get_parent(ctypes.byref(parent), info.DevInst, 0) == _CR_SUCCESS
            # An FTDI port is an FTDIBUS child that reports a generic "USB
            # Serial Port"; the product string is on its USB parent. A port that
            # is itself the USB node (Prolific, CDC) carries its own, and its
            # parent is the hub.
            own = bus_description(info.DevInst)
            if instance_id.upper().startswith("USB\\") or not has_parent:
                description = own
            else:
                description = bus_description(parent.value) or own
            records.append({"instance_id": instance_id,
                            "parent_id": device_id(parent.value) if has_parent else "",
                            "description": description,
                            "port": port_name(instance_id)})
    finally:
        destroy(devs)
    return records


if __name__ == "__main__":
    print(json.dumps(find_choppers(), indent=2))
