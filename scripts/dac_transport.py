"""USB HID discovery and raw report transport (Linux hidraw, Windows hidapi)."""

from __future__ import annotations

import errno
import os
import select
import sys
import threading
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"

if not IS_WINDOWS:
    import fcntl


class HidError(RuntimeError):
    pass


class HidPermissionError(HidError):
    pass


class HidDeviceMissing(HidError):
    pass


class HidDeviceChanged(HidError):
    pass


@dataclass(frozen=True)
class HidReport:
    report_id: int
    kind: str
    length: int  # bytes excluding the report ID


def parse_reports(descriptor: bytes) -> frozenset[HidReport]:
    """Read the input, output and feature report lengths from the HID items."""
    main_items = {0x80: "input", 0x90: "output", 0xB0: "feature"}
    report_id = report_size = report_count = 0
    stack: list[tuple[int, int, int]] = []
    bits: dict[tuple[int, str], int] = {}
    offset = 0
    while offset < len(descriptor):
        prefix = descriptor[offset]
        offset += 1
        if prefix == 0xFE:
            if offset + 2 > len(descriptor):
                return frozenset()
            offset += 2 + descriptor[offset]
            if offset > len(descriptor):
                return frozenset()
            continue
        size = (0, 1, 2, 4)[prefix & 3]
        end = offset + size
        if end > len(descriptor):
            return frozenset()
        value = int.from_bytes(descriptor[offset:end], "little")
        offset = end
        tag = prefix & 0xFC
        if tag == 0x74:
            report_size = value
        elif tag == 0x84:
            if not 1 <= value <= 255:
                return frozenset()
            report_id = value
        elif tag == 0x94:
            report_count = value
        elif tag == 0xA4:
            stack.append((report_id, report_size, report_count))
        elif tag == 0xB4:
            if not stack:
                return frozenset()
            report_id, report_size, report_count = stack.pop()
        elif tag in main_items:
            key = (report_id, main_items[tag])
            bits[key] = bits.get(key, 0) + report_size * report_count
    return frozenset(HidReport(report_id, kind, (length + 7) // 8) for (report_id, kind), length in bits.items())


@dataclass(frozen=True)
class HidInterface:
    node: str  # Linux: /dev/hidrawN, Windows: hidapi device path
    sysfs: Path | None
    instance: Path | None
    name: str
    vendor_id: int
    product_id: int
    reports: frozenset[HidReport]

    def is_current(self) -> bool:
        if self.sysfs is None or self.instance is None:
            return _windows_path_present(self.node)
        try:
            return self.sysfs.resolve(strict=True) == self.instance
        except OSError:
            return False


def scan_hidraw(
    sysfs: Path | None = None, dev: Path | None = None, usb_ids: Collection[tuple[int, int]] | None = None
) -> list[HidInterface]:
    """Enumerate USB HID interfaces (Linux: without opening nodes; Windows: via hidapi)."""
    if sysfs is None and dev is None and IS_WINDOWS:
        return scan_windows(usb_ids)
    sysfs = sysfs if sysfs is not None else Path("/sys/class/hidraw")
    dev = dev if dev is not None else Path("/dev")
    interfaces = []
    for entry in sorted(sysfs.glob("hidraw*")):
        try:
            instance = entry.resolve(strict=True)
            device = instance / "device"
            properties = dict(
                line.split("=", 1) for line in (device / "uevent").read_text().splitlines() if "=" in line
            )
            bus, vendor, product = (int(part, 16) for part in properties.get("HID_ID", "").split(":"))
            if bus != 3:  # BUS_USB
                continue
        except (OSError, ValueError):
            continue
        try:
            reports = parse_reports((device / "report_descriptor").read_bytes())
        except OSError:
            reports = frozenset()
        if usb_ids is not None and (vendor, product) not in usb_ids:
            continue
        interface = HidInterface(
            str(dev / entry.name), entry, instance, properties.get("HID_NAME", ""), vendor, product, reports
        )
        if interface.is_current():
            interfaces.append(interface)
    return interfaces


class HidrawTransport:
    def __init__(self, interface: HidInterface):
        self.interface = interface
        if not interface.is_current():
            raise HidDeviceChanged("Urządzenie USB zmieniło się. Odczytaj jego stan ponownie.")
        try:
            self._fd = os.open(interface.node, os.O_RDWR | os.O_NONBLOCK)
        except PermissionError as exc:
            raise HidPermissionError(f"Brak dostępu do {interface.node}. Sprawdź regułę udev na hoście.") from exc
        except FileNotFoundError as exc:
            raise HidDeviceMissing(f"Węzeł {interface.node} jest niedostępny.") from exc
        except OSError as exc:
            raise HidError(f"Nie można otworzyć {interface.node}: {exc.strerror}.") from exc
        try:
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not interface.is_current():
                raise HidDeviceChanged("Urządzenie USB zmieniło się. Odczytaj jego stan ponownie.")
        except BlockingIOError as exc:
            self.close()
            raise HidError("DAC jest zajęty przez inną operację aplikacji.") from exc
        except OSError as exc:
            self.close()
            raise HidError(f"Nie można zablokować interfejsu {interface.node}: {exc.strerror}.") from exc
        except HidError:
            self.close()
            raise

    def close(self) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            os.close(fd)

    def _descriptor(self) -> int:
        if self._fd is None:
            raise HidDeviceMissing("Połączenie z DAC-em zostało zamknięte.")
        return self._fd

    def write(self, report: bytes) -> None:
        try:
            if os.write(self._descriptor(), report) != len(report):
                raise HidError("Niepełny zapis raportu HID.")
        except OSError as exc:
            raise self._io_error(exc) from exc

    def write_report(self, report: bytes) -> None:
        self.write(report)

    def read(self, size: int, timeout: float | None = None) -> bytes | None:
        fd = self._descriptor()
        try:
            if timeout is not None and not select.select([fd], [], [], timeout)[0]:
                return None
            data = os.read(fd, size)
        except BlockingIOError:
            return None
        except OSError as exc:
            raise self._io_error(exc) from exc
        if not data:
            raise HidDeviceMissing("DAC został odłączony podczas operacji HID.")
        return data

    def read_report(self, timeout_ms: int, size: int = 64) -> bytes | None:
        return self.read(size, timeout=max(0.0, timeout_ms / 1000.0))

    def drain(self, max_packets: int = 64, size: int = 64) -> None:
        for _ in range(max_packets):
            if self.read(size) is None:
                return

    @staticmethod
    def _io_error(exc: OSError) -> HidError:
        if exc.errno in (errno.ENODEV, errno.ENXIO, errno.ESHUTDOWN):
            return HidDeviceMissing("DAC został odłączony podczas operacji HID.")
        return HidError(f"Błąd komunikacji HID: {exc.strerror}.")


# --- Windows (hidapi) -----------------------------------------------------------------------------

_DESCRIPTOR_CACHE: dict[str, frozenset[HidReport]] = {}


def _hid_module():
    try:
        import hid  # PyPI package "hidapi"
    except ImportError as exc:
        raise HidError("On Windows the hidapi package is required: pip install hidapi") from exc
    return hid


def _path_str(path: bytes | str) -> str:
    return path.decode("utf-8", "replace") if isinstance(path, bytes) else path


def _windows_path_present(node: str) -> bool:
    try:
        return any(_path_str(item["path"]) == node for item in _hid_module().enumerate())
    except HidError:
        return False


def _windows_reports(hid, path: str) -> frozenset[HidReport]:
    """Read the report descriptor once per device path (hidapi needs an open handle for it)."""
    cached = _DESCRIPTOR_CACHE.get(path)
    if cached is not None:
        return cached
    device = hid.device()
    try:
        device.open_path(path.encode("utf-8"))
        try:
            reports = parse_reports(bytes(device.get_report_descriptor()))
        finally:
            device.close()
    except (OSError, ValueError, AttributeError):
        return frozenset()  # not cached: the device may be briefly busy
    _DESCRIPTOR_CACHE[path] = reports
    return reports


def scan_windows(usb_ids: Collection[tuple[int, int]] | None = None) -> list[HidInterface]:
    """Enumerate USB HID interfaces via hidapi. Only interfaces with a requested VID:PID are opened."""
    hid = _hid_module()
    interfaces = []
    for item in hid.enumerate():
        ids = (item["vendor_id"], item["product_id"])
        if usb_ids is not None and ids not in usb_ids:
            continue
        path = _path_str(item["path"])
        reports = _windows_reports(hid, path) if usb_ids is not None else frozenset()
        interfaces.append(HidInterface(path, None, None, item.get("product_string") or "", ids[0], ids[1], reports))
    return interfaces


_WINDOWS_BUSY: set[str] = set()
_WINDOWS_BUSY_LOCK = threading.Lock()


class HidapiTransport:
    """Same interface as HidrawTransport, backed by hidapi (Windows)."""

    def __init__(self, interface: HidInterface):
        self.interface = interface
        self._device = None
        hid = _hid_module()
        if not interface.is_current():
            raise HidDeviceChanged("The USB device changed. Read its state again.")
        with _WINDOWS_BUSY_LOCK:
            if interface.node in _WINDOWS_BUSY:
                raise HidError("The DAC is busy with another operation of this app.")
            _WINDOWS_BUSY.add(interface.node)
        device = hid.device()
        try:
            device.open_path(interface.node.encode("utf-8"))
        except OSError as exc:
            self._release()
            raise HidError(f"Cannot open {interface.node}: {exc}") from exc
        except BaseException:
            self._release()
            raise
        self._device = device

    def _release(self) -> None:
        with _WINDOWS_BUSY_LOCK:
            _WINDOWS_BUSY.discard(self.interface.node)

    def close(self) -> None:
        device, self._device = self._device, None
        if device is not None:
            try:
                device.close()
            finally:
                self._release()

    def _handle(self):
        if self._device is None:
            raise HidDeviceMissing("The connection to the DAC was closed.")
        return self._device

    def write(self, report: bytes) -> None:
        try:
            written = self._handle().write(report)
        except OSError as exc:
            raise HidDeviceMissing("The DAC was disconnected during an HID operation.") from exc
        if written is None or written < 0:
            raise HidDeviceMissing("HID report write failed (DAC unplugged?).")
        if written != len(report):
            raise HidError("Incomplete HID report write.")

    def write_report(self, report: bytes) -> None:
        self.write(report)

    def read(self, size: int, timeout: float | None = None) -> bytes | None:
        device = self._handle()
        timeout_ms = 0 if timeout is None else max(0, int(timeout * 1000))
        try:
            data = device.read(size, timeout_ms)
        except OSError as exc:
            raise HidDeviceMissing("The DAC was disconnected during an HID operation.") from exc
        return bytes(data) if data else None

    def read_report(self, timeout_ms: int, size: int = 64) -> bytes | None:
        return self.read(size, timeout=max(0.0, timeout_ms / 1000.0))

    def drain(self, max_packets: int = 64, size: int = 64) -> None:
        for _ in range(max_packets):
            if self.read(size) is None:
                return


if IS_WINDOWS:
    HidrawTransport = HidapiTransport  # drivers import this name


def ensure_utf8_console() -> None:
    """Windows consoles default to a legacy code page (e.g. cp932) that cannot print the app's messages."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
