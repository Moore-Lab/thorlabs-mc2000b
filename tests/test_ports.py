"""mc2000b.ports: telling the chopper from every other USB-serial device.

The records below are what SetupAPI returned on the rig PC on 2026-11-02 (a
motherboard UART, a Prolific adapter behind a hub, and the chopper). The live
test reads USB descriptors only: find_choppers never opens a port.
"""
import sys
import types

import pytest

from mc2000b import ports
from mc2000b.ports import chopper_from_record, find_choppers

CHOPPER = {"instance_id": r"FTDIBUS\VID_0403+PID_6001+1904305195-05A\0000",
           "parent_id": r"USB\VID_0403&PID_6001\1904305195-05",
           "description": "MC2000 Optical Chopper", "port": "COM9"}
UART = {"instance_id": r"ACPI\PNP0501\SIOBUAR2", "parent_id": r"ACPI\PNP0A05\3",
        "description": "", "port": "COM1"}
PROLIFIC = {"instance_id": r"USB\VID_067B&PID_2303\6&130B78A6&1&1",
            "parent_id": r"USB\VID_05E3&PID_0610\5&E8DD70A&0&4",
            "description": "USB-Serial Controller D", "port": "COM8"}
EXPECTED = {"port": "COM9", "serial": "1904305195-05", "description": "MC2000 Optical Chopper",
            "vid": 1027, "pid": 24577}


def test_the_chopper_record():
    assert chopper_from_record(CHOPPER) == EXPECTED


def test_other_devices_are_not_choppers():
    assert chopper_from_record(UART) is None
    assert chopper_from_record(PROLIFIC) is None
    plain_ftdi = dict(CHOPPER, description="FT232R USB UART")
    assert chopper_from_record(plain_ftdi) is None
    other_vid = dict(CHOPPER, instance_id=r"FTDIBUS\VID_0404+PID_6001+X\0000",
                     parent_id=r"USB\VID_0404&PID_6001\X")
    assert chopper_from_record(other_vid) is None
    assert chopper_from_record(dict(CHOPPER, port="")) is None


def test_product_string_match_is_lenient():
    for desc in ("mc2000 optical chopper", "MC2000B Optical Chopper", " MC2000 "):
        assert chopper_from_record(dict(CHOPPER, description=desc)) is not None


def test_serial_number_without_a_usb_parent():
    rec = dict(CHOPPER, parent_id="")
    assert chopper_from_record(rec)["serial"] == "1904305195-05"
    no_serial = dict(CHOPPER, parent_id=r"USB\VID_0403&PID_6001\5&1A2B3C&0&2")
    assert chopper_from_record(no_serial)["serial"] == ""


def test_find_choppers_sorts_by_port_number(monkeypatch):
    second = dict(CHOPPER, port="COM10", parent_id=r"USB\VID_0403&PID_6001\OTHER")
    monkeypatch.setattr(ports, "_WINDOWS", True)
    monkeypatch.setattr(ports, "_windows_records", lambda: [second, UART, CHOPPER, PROLIFIC])
    assert [c["port"] for c in find_choppers()] == ["COM9", "COM10"]


def test_find_choppers_never_raises(monkeypatch):
    def broken():
        raise OSError("SetupAPI exploded")
    monkeypatch.setattr(ports, "_WINDOWS", True)
    monkeypatch.setattr(ports, "_windows_records", broken)
    assert find_choppers() == []


def _fake_list_ports(monkeypatch, entries):
    serial = types.ModuleType("serial")
    tools = types.ModuleType("serial.tools")
    list_ports = types.ModuleType("serial.tools.list_ports")
    list_ports.comports = lambda: entries
    serial.tools = tools
    tools.list_ports = list_ports
    monkeypatch.setitem(sys.modules, "serial", serial)
    monkeypatch.setitem(sys.modules, "serial.tools", tools)
    monkeypatch.setitem(sys.modules, "serial.tools.list_ports", list_ports)


def _port(device, vid, pid, product, description, serial_number):
    return types.SimpleNamespace(device=device, vid=vid, pid=pid, product=product,
                                 description=description, serial_number=serial_number)


def test_list_ports_path(monkeypatch):
    _fake_list_ports(monkeypatch, [
        _port("/dev/ttyUSB1", 0x0403, 0x6001, "FT232R USB UART", "FT232R USB UART", "AB12"),
        _port("/dev/ttyUSB0", 0x0403, 0x6001, "MC2000 Optical Chopper",
              "MC2000 Optical Chopper - MC2000 Optical Chopper", "1904305195-05"),
        _port("/dev/ttyS0", None, None, None, "n/a", None),
    ])
    monkeypatch.setattr(ports, "_WINDOWS", False)
    assert find_choppers() == [dict(EXPECTED, port="/dev/ttyUSB0")]


def test_list_ports_absent(monkeypatch):
    monkeypatch.setitem(sys.modules, "serial", None)
    monkeypatch.setattr(ports, "_WINDOWS", False)
    assert find_choppers() == []


@pytest.mark.skipif(sys.platform != "win32", reason="SetupAPI")
def test_live_enumeration_is_well_formed():
    found = find_choppers()
    assert isinstance(found, list)
    for c in found:
        assert set(c) == {"port", "serial", "description", "vid", "pid"}
        assert (c["vid"], c["pid"]) == (0x0403, 0x6001)
