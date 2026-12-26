"""Device access on Windows: ROG Astral via NVAPI, WireView Pro II via its COM port."""
import ctypes
import logging
import sys
import time

import serial
from serial.tools import list_ports

import astral_core as core

log = logging.getLogger("astral-pins")

# ------------------------------------------------------------------ NVAPI ---
# Only read functions are looked up. NVAPI's I2C write function is deliberately absent:
# writing to the wrong device on a GPU's I2C bus can damage the card.
# Constants cross-checked against LibreHardwareMonitor and humza-khalid/12vhpwr-guard.
FN_INITIALIZE = 0x0150E828
FN_UNLOAD = 0xD22BDD7E
FN_ENUM_GPUS = 0xE5AC921F
FN_PCI_IDS = 0x2DDFB66E
FN_FULL_NAME = 0xCEEE8E9F
FN_I2C_READ_EX = 0x4D7B0709

SENSOR_ADDR, SENSOR_REG, SENSOR_PORT = 0x2B, 0x80, 1

# PCI subsystem ids of cards reported to carry the sensor
ASTRAL_IDS = {
    0x89DE1043: "RTX 5080 OC", 0x89DF1043: "RTX 5080", 0x8A2B1043: "RTX 5080 OC White",
    0x8A451043: "RTX 5080 OC Hatsune Miku",
    0x89E31043: "RTX 5090 OC", 0x89EA1043: "RTX 5090D OC", 0x89EC1043: "RTX 5090 LC",
    0x89FF1043: "RTX 5090", 0x8A2E1043: "RTX 5090 OC White", 0x8A3C1043: "RTX 5090 BTF OC",
    0x8A5A1043: "RTX 5090 BTF OC", 0x8A611043: "RTX 5090 Matrix",
}


class NvI2cInfo(ctypes.Structure):
    """NV_I2C_INFO_V3, 64 bytes on x64."""
    _fields_ = [("version", ctypes.c_uint32), ("displayMask", ctypes.c_uint32),
                ("bIsDDCPort", ctypes.c_uint8), ("i2cDevAddress", ctypes.c_uint8),
                ("pbI2cRegAddress", ctypes.c_void_p), ("regAddrSize", ctypes.c_uint32),
                ("pbData", ctypes.c_void_p), ("cbSize", ctypes.c_uint32),
                ("i2cSpeed", ctypes.c_uint32), ("i2cSpeedKhz", ctypes.c_uint32),
                ("portId", ctypes.c_uint8), ("bIsPortIdSet", ctypes.c_uint32)]


class Astral:
    """Per-pin sensor of an ASUS ROG Astral card. Raises OSError when unavailable."""

    def __init__(self):
        if sys.maxsize <= 2 ** 32 or ctypes.sizeof(NvI2cInfo) != 64:
            raise OSError("a 64-bit build is required")
        try:
            dll = ctypes.WinDLL("nvapi64.dll")
        except OSError:
            raise OSError("NVIDIA driver not found (nvapi64.dll)") from None
        query = dll.nvapi_QueryInterface
        query.argtypes, query.restype = [ctypes.c_uint32], ctypes.c_void_p

        def bind(fid, *argtypes):
            ptr = query(fid)
            if not ptr:
                raise OSError(f"NVAPI function {fid:#010x} missing in this driver")
            return ctypes.CFUNCTYPE(ctypes.c_int, *argtypes)(ptr)

        u32p = ctypes.POINTER(ctypes.c_uint32)
        self._unload = bind(FN_UNLOAD)
        self._enum = bind(FN_ENUM_GPUS, ctypes.POINTER(ctypes.c_void_p), u32p)
        self._pci = bind(FN_PCI_IDS, ctypes.c_void_p, u32p, u32p, u32p, u32p)
        self._name = bind(FN_FULL_NAME, ctypes.c_void_p, ctypes.c_char_p)
        self._i2c_read = bind(FN_I2C_READ_EX, ctypes.c_void_p, ctypes.POINTER(NvI2cInfo), u32p)
        status = bind(FN_INITIALIZE)()
        if status:
            raise OSError(f"NvAPI_Initialize failed ({status})")
        try:
            self.gpus = self._list_gpus()
            match = next((g for g in self.gpus if g[2] in ASTRAL_IDS), None)
            if match is None:
                found = ", ".join(f"{n} [{s:08X}]" for _, n, s in self.gpus) or "no NVIDIA GPU"
                raise OSError(f"no supported ROG Astral card (found: {found})")
            self._gpu, _, sub = match
            self.model = "ROG Astral " + ASTRAL_IDS[sub]
            self.read()                         # prove that the chip answers
        except OSError:
            self.close()
            raise

    def _list_gpus(self):
        handles, count = (ctypes.c_void_p * 64)(), ctypes.c_uint32()
        status = self._enum(handles, ctypes.byref(count))
        if status:
            raise OSError(f"NvAPI_EnumPhysicalGPUs failed ({status})")
        gpus = []
        for h in handles[:count.value]:
            ids = [ctypes.c_uint32() for _ in range(4)]      # device, subsystem, revision, ext
            if self._pci(h, *map(ctypes.byref, ids)):
                continue
            name = ctypes.create_string_buffer(64)
            ok = self._name(h, name) == 0
            gpus.append((h, name.value.decode(errors="replace") if ok else "NVIDIA GPU",
                         ids[1].value))
        return gpus

    def read(self):
        data = (ctypes.c_uint8 * core.ASTRAL_BLOCK)()
        reg = ctypes.c_uint8(SENSOR_REG)
        info = NvI2cInfo(
            version=ctypes.sizeof(NvI2cInfo) | 3 << 16,
            i2cDevAddress=SENSOR_ADDR << 1,
            pbI2cRegAddress=ctypes.addressof(reg), regAddrSize=1,
            pbData=ctypes.addressof(data), cbSize=len(data),
            i2cSpeed=0xFFFF, i2cSpeedKhz=4,     # "deprecated" marker, 100 kHz
            portId=SENSOR_PORT, bIsPortIdSet=1)
        unused = ctypes.c_uint32()
        status = self._i2c_read(self._gpu, ctypes.byref(info), ctypes.byref(unused))
        if status:
            raise OSError(f"sensor read failed (NVAPI {status})")
        pins = core.decode_astral(bytes(data))
        if not core.plausible(pins):
            raise OSError(f"sensor returned implausible data ({bytes(data).hex()})")
        return {"pins": pins, "model": self.model}

    def close(self):
        self._unload()


# --------------------------------------------------------------- WireView ---
class WireView:
    """WireView Pro II on its USB COM port. Raises OSError when unavailable."""

    def __init__(self, port=None):
        ports = [port] if port else [p.device for p in list_ports.comports()
                                     if (p.vid, p.pid) == (0x0483, 0x5740)]
        if not ports:
            raise OSError("not connected")
        err = None
        for name in ports:
            try:
                self._open(name)
                return
            except OSError as e:                # serial.SerialException is an OSError
                err = e
        raise OSError(str(err))

    def _open(self, name):
        s = self.ser = serial.Serial(baudrate=115200, timeout=1.0, write_timeout=1.0)
        s.port = name
        s.dtr = s.rts = False                   # RTS makes the device send its welcome text
        s.open()
        try:
            time.sleep(0.2)
            self.model, self.fw = core.decode_wireview_vendor(
                self._cmd(core.WV_CMD_VENDOR, 3))
            self.port = name
        except OSError:
            s.close()
            raise

    def _cmd(self, cmd, n):
        self.ser.reset_input_buffer()
        self.ser.write(bytes([cmd]))
        return self.ser.read(n)

    def read(self):
        d = core.decode_wireview(self._cmd(core.WV_CMD_SENSORS, core.WV_FRAME))
        d.update(model=self.model, fw=self.fw)
        return d

    def screen(self, name):
        """Switch the device's display; only the five known screens are possible."""
        self.ser.write(bytes([core.WV_CMD_SCREEN, core.WV_SCREENS[name]]))

    def close(self):
        self.ser.close()


class Link:
    """Keeps one device connected. poll() returns a reading or None, and never raises.

    fresh tells whether the last poll() asked the device or returned the reading before."""
    MAX_FAILS = 3

    def __init__(self, name, factory, retry_s, every_s=0):
        """every_s: the device has no newer value sooner, so the last one is returned."""
        self.name, self.factory, self.retry_s, self.every_s = name, factory, retry_s, every_s
        self.last, self.last_t = None, 0.0
        self.dev, self.err, self.fails, self.next_try = None, "connecting", 0, 0.0
        self._logged, self.fresh = None, True

    def _note(self, msg):
        if msg != self._logged:                 # one line per change, not one per second
            self._logged = msg
            log.info("%s: %s", self.name, msg)

    def poll(self):
        self.fresh = True
        try:
            if self.dev is None:
                if time.monotonic() < self.next_try:
                    return None
                self.next_try = time.monotonic() + self.retry_s
                self.dev = self.factory()
                self.fails = 0
                self._note(f"connected, {self.dev.model}")
            now = time.monotonic()
            if self.last is None or now - self.last_t >= self.every_s - 0.005:
                self.last = self.dev.read()
                self.last_t = now
            else:
                self.fresh = False
            self.fails, self.err = 0, None
            return self.last
        except Exception as e:
            self.last = None
            self.err = str(e)
            if self.dev is None:
                self._note(f"unavailable, {e}")
            else:
                self.fails += 1
                if self.fails >= self.MAX_FAILS:
                    self._note(f"lost, {e}")
                    self.close()
            return None

    def close(self):
        dev, self.dev, self.last = self.dev, None, None
        if dev is not None:
            try:
                dev.close()
            except Exception:
                pass
