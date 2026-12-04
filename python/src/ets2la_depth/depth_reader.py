from __future__ import annotations

import ctypes
import logging
import struct
import time
from typing import Optional, NamedTuple

import numpy as np
from . import __version__

CONTROL_MAGIC = 0x44435445
DATA_MAGIC = 0x44445445
CONTROL_NAME = "Local\\ETS2LA_Depth_Control"
DATA_NAME_FMT = "Local\\ETS2LA_Depth_Data_{}"
EVENT_NAMES = ("Local\\ETS2LA_Depth_Frame0", "Local\\ETS2LA_Depth_Frame1")

CONTROL_BYTES = 4096
SLOT_HEADER_BYTES = 256
MAX_READERS = 32
READER_TIMEOUT_MS = 10000

# Bump whenever ControlBlock/DataHeader layout or semantics change in any way.
PROTOCOL_VERSION = 1

CTL_MAGIC = 0
CTL_VERSION = 4
CTL_DLL_VERSION = 32
CTL_SLOT_COUNT = 8
CTL_MAX_READERS = 12
CTL_QPC_FREQ = 16
CTL_WRITER_PID = 24
CTL_GENERATION = 64
CTL_PUBLISHING = 68
CTL_LATEST = 72
CTL_PUBLISHED = 80
CTL_DROPPED = 88
CTL_LAST_PUBLISH_QPC = 96
CTL_READERS = 128
READER_STRIDE = 64

# DataHeader: magic, version, generation, slot_count, slot_stride, slots_offset, width, height, stride, format, bytes_per_pixel, pad, total_size
DATA_HEADER_FMT = "<IIIIQQIIIIIIQ"

# SlotHeader: seq, frame_index, timestamp_qpc, publish_qpc
SLOT_FMT = "<QQQQ"

SYNCHRONIZE = 0x00100000
FILE_MAP_WRITE = 0x0002
FILE_MAP_READ = 0x0004

_LAYOUTS = {
    54: "Float16",  # DXGI_FORMAT_R16_FLOAT
}

SKY_VALUE = -65504.0


def _load_kernel32():
    try:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
    except (AttributeError, OSError):
        return None
    from ctypes import wintypes as wt

    k.OpenFileMappingW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
    k.OpenFileMappingW.restype = wt.HANDLE
    k.MapViewOfFile.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_size_t]
    k.MapViewOfFile.restype = ctypes.c_void_p
    k.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    k.UnmapViewOfFile.restype = wt.BOOL
    k.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
    k.OpenEventW.restype = wt.HANDLE
    k.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    k.WaitForSingleObject.restype = wt.DWORD
    k.CloseHandle.argtypes = [wt.HANDLE]
    k.CloseHandle.restype = wt.BOOL
    k.GetTickCount64.argtypes = []
    k.GetTickCount64.restype = ctypes.c_uint64
    k.QueryPerformanceCounter.argtypes = [ctypes.POINTER(ctypes.c_int64)]
    k.QueryPerformanceCounter.restype = wt.BOOL
    k.GetCurrentProcessId.argtypes = []
    k.GetCurrentProcessId.restype = wt.DWORD
    return k


kernel32 = _load_kernel32()


class _Guard:
    def __init__(self, handle, addr):
        self.handle = handle
        self.addr = addr

    def __del__(self):
        try:
            if self.addr:
                kernel32.UnmapViewOfFile(self.addr)
            if self.handle:
                kernel32.CloseHandle(self.handle)
        except Exception:
            pass


class _DataMapping:
    def __init__(self, handle, addr, generation):
        self.guard = _Guard(handle, addr)
        self.addr = addr
        self.generation = generation
        head = (ctypes.c_ubyte * 4096).from_address(addr)
        (magic, version, gen, self.slot_count, self.slot_stride, self.slots_offset,
         self.width, self.height, self.stride, self.format, self.bytes_per_pixel,
         _pad, self.total_size) = struct.unpack_from(DATA_HEADER_FMT, head, 0)
        if magic != DATA_MAGIC or version != PROTOCOL_VERSION or gen != generation or self.slot_count == 0:
            raise OSError("data mapping header invalid")
        self.buf = (ctypes.c_ubyte * self.total_size).from_address(addr)
        self.buf._guard = self.guard
        self.layout = _LAYOUTS.get(self.format, "unknown")


class DepthFrame:
    """One depth frame: (H, W) float16 view-space z in meters, negative in front of the camera, -65504 is sky.

    The size is the game's render resolution, which can differ from the window size.
    """

    __slots__ = ("pixels", "width", "height", "format", "layout", "frame_index", "timestamp_qpc", "publish_qpc", "_check", "_reader")

    def is_valid(self) -> bool:
        """Always True for copies. For copy=False frames: False if the writer overwrote the frame while you were reading it (discard the result)."""
        return True if self._check is None else self._check()

    def age_ms(self) -> float:
        """Milliseconds since the game presented this frame."""
        return self._reader.ticks_to_ms(self._reader.qpc_now() - self.timestamp_qpc)

    def to_meters(self, sky: float = float("inf")) -> np.ndarray:
        """(H, W) float32 distance in meters in front of the camera. Sky pixels become `sky`."""
        raw = self.pixels.astype(np.float32)
        out = -raw
        out[raw <= SKY_VALUE + 1.0] = sky
        return out

    def map_from_frame_pixel(self, frame_width: int, frame_height: int, x, y):
        """Pixel (x, y) of another image of the same view (for example an ets2la_capture
        frame of frame_width x frame_height) -> (depth_x, depth_y). x and y may be numpy arrays."""
        dx = np.clip(((np.asarray(x) + 0.5) / frame_width * self.width).astype(np.int64), 0, self.width - 1)
        dy = np.clip(((np.asarray(y) + 0.5) / frame_height * self.height).astype(np.int64), 0, self.height - 1)
        return dx, dy

    def meters_at(self, x: int, y: int) -> float:
        """Distance in meters at a depth map pixel (inf for sky)."""
        raw = float(self.pixels[y, x])
        return float("inf") if raw <= SKY_VALUE + 1.0 else -raw

    def to_colormap(self, near: float = 1.0, far: float = 200.0) -> np.ndarray:
        """(H, W, 3) uint8 BGR preview, log scaled between near and far meters (sky = black). Needs OpenCV."""
        import cv2

        m = self.to_meters(sky=far)
        t = (np.log(np.clip(m, near, far)) - np.log(near)) / (np.log(far) - np.log(near))
        img = cv2.applyColorMap((255 - t * 255).astype(np.uint8), cv2.COLORMAP_TURBO)
        img[self.pixels <= SKY_VALUE + 1.0] = 0
        return img


_logger = logging.getLogger("ets2la_depth")
_mismatch_reported = False


class VersionInfo(NamedTuple):
    dll_version: str = "unknown"
    dll_protocol: int = 0
    client_version: str = __version__
    client_protocol: int = PROTOCOL_VERSION


class DepthReader:
    """Lock-free reader.

    The constructor tries to connect once, and if that fails, `connected()` stays
    False and get_frame() / get_latest_frame() silently keep retrying the
    connection in the background until the depth DLL shows up.
    """

    def __init__(self):
        if kernel32 is None:
            raise OSError("ets2la_depth only works on Windows")
        self._qpc = ctypes.c_int64()
        self._ctl_handle = None
        self._ctl_addr = 0
        self._events = [None, None]
        self._map: Optional[_DataMapping] = None
        self._entry_addr = 0
        self._my_id = 0
        self._last_index = 0
        self._freq = 0
        self._last_reconnect = 0.0
        self._c_latest = None
        self._c_gen = None
        self.last_error = ""
        self._version_info = VersionInfo()
        self._connect()

    def version_info(self) -> VersionInfo:
        """Version and protocol of the DLL this client last found, and of this client."""
        return self._version_info

    def connected(self) -> bool:
        return self._ctl_addr != 0

    def get_frame(self, timeout_ms: int = 1000, copy: bool = True) -> Optional[DepthFrame]:
        """Block until a frame newer than the last one returned exists.

        Returns None on timeout. copy=False returns a zero-copy view into
        shared memory (check frame.is_valid() after using it).
        """
        return self._acquire(True, timeout_ms, copy)

    def get_latest_frame(self, copy: bool = True) -> Optional[DepthFrame]:
        """Non-blocking: the newest frame right now (may repeat the last one)."""
        return self._acquire(False, 0, copy)

    def get_frame_near(self, timestamp_qpc: int, tolerance_ms: float = 10.0, timeout_ms: int = 1000, copy: bool = True) -> Optional[DepthFrame]:
        """Returns the depth frame that belongs to an ets2la_capture frame: the published
        frame whose timestamp_qpc is closest to `timestamp_qpc` and at most tolerance_ms
        away. Both plugins stamp the QPC time of the game's Present() call, so matching
        frames differ by well under one frame time. Waits up to timeout_ms for the
        frame to be published. Returns None if no frame within the tolerance exists.
        """
        if not self.connected():
            now = time.perf_counter()
            if now - self._last_reconnect >= 0.25:
                self._last_reconnect = now
                self._connect()
            if not self.connected():
                time.sleep(min(timeout_ms, 50) / 1000.0)
                return None
        self._heartbeat()
        tol = int(tolerance_ms * self._freq / 1000.0)
        deadline = time.perf_counter() + timeout_ms / 1000.0
        while True:
            latest = self._c_latest.value
            if latest:
                m = self._ensure_mapping(self._c_gen.value)
                best = None
                newest_later = False
                if m is not None:
                    oldest = max(1, latest - (m.slot_count - 2))
                    for index in range(latest, oldest - 1, -1):
                        slot_off = m.slots_offset + (index % m.slot_count) * m.slot_stride
                        s1, idx, ts, pub = struct.unpack_from(SLOT_FMT, m.buf, slot_off)
                        if (s1 & 1) or idx != index:
                            continue
                        delta = abs(ts - timestamp_qpc)
                        if best is None or delta < best[0]:
                            best = (delta, (m, slot_off, s1, idx, ts, pub))
                        if index == latest and ts > timestamp_qpc + tol:
                            newest_later = True
                if best is not None and best[0] <= tol:
                    frame = self._make_frame(*best[1], copy)
                    if frame is not None:
                        self._last_index = max(self._last_index, frame.frame_index)
                        return frame
                    continue
                if best is not None and newest_later:
                    return None
            if time.perf_counter() >= deadline:
                return None
            ev = self._events[(latest + 1) & 1]
            kernel32.WaitForSingleObject(ev, 2)
            self._heartbeat()

    def stats(self) -> dict:
        if not self.connected():
            return {}
        u64 = lambda off: ctypes.c_uint64.from_address(self._ctl_addr + off).value
        u32 = lambda off: ctypes.c_uint32.from_address(self._ctl_addr + off).value
        return {
            "latest_frame": u64(CTL_LATEST),
            "frames_published": u64(CTL_PUBLISHED),
            "frames_dropped": u64(CTL_DROPPED),
            "generation": u32(CTL_GENERATION),
            "publishing": bool(u32(CTL_PUBLISHING)),
            "writer_pid": u32(CTL_WRITER_PID),
        }

    def qpc_now(self) -> int:
        kernel32.QueryPerformanceCounter(ctypes.byref(self._qpc))
        return self._qpc.value

    def ticks_to_ms(self, ticks: int) -> float:
        return ticks * 1000.0 / self._freq if self._freq else 0.0

    def close(self):
        self._unregister()
        self._map = None
        self._c_latest = None
        self._c_gen = None
        if self._ctl_addr:
            kernel32.UnmapViewOfFile(self._ctl_addr)
            self._ctl_addr = 0
        if self._ctl_handle:
            kernel32.CloseHandle(self._ctl_handle)
            self._ctl_handle = None
        for i, e in enumerate(self._events):
            if e:
                kernel32.CloseHandle(e)
                self._events[i] = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _fail(self, msg: str) -> bool:
        self.last_error = msg
        return False

    def _connect(self) -> bool:
        self.close()
        h = kernel32.OpenFileMappingW(FILE_MAP_READ | FILE_MAP_WRITE, False, CONTROL_NAME)
        if not h:
            return False
        addr = kernel32.MapViewOfFile(h, FILE_MAP_READ | FILE_MAP_WRITE, 0, 0, CONTROL_BYTES)
        if not addr:
            kernel32.CloseHandle(h)
            return self._fail("MapViewOfFile(control) failed")
        magic = ctypes.c_uint32.from_address(addr + CTL_MAGIC).value
        if magic != CONTROL_MAGIC:
            kernel32.UnmapViewOfFile(addr)
            kernel32.CloseHandle(h)
            return self._fail("depth DLL not ready")
        version = ctypes.c_uint32.from_address(addr + CTL_VERSION).value
        dll_version = ctypes.string_at(addr + CTL_DLL_VERSION, 32).split(b"\0")[0].decode("ascii", "replace")
        self._version_info = VersionInfo(dll_version or "unknown", version)
        if version != PROTOCOL_VERSION:
            global _mismatch_reported
            if not _mismatch_reported:
                _mismatch_reported = True
                _logger.warning("protocol mismatch: DLL v%s uses protocol %d, this client v%s uses protocol %d", *self._version_info)
            kernel32.UnmapViewOfFile(addr)
            kernel32.CloseHandle(h)
            return self._fail("depth DLL protocol version mismatch")
        events = [kernel32.OpenEventW(SYNCHRONIZE, False, n) for n in EVENT_NAMES]
        if not all(events):
            for e in events:
                if e:
                    kernel32.CloseHandle(e)
            kernel32.UnmapViewOfFile(addr)
            kernel32.CloseHandle(h)
            return self._fail("OpenEvent failed")

        self._ctl_handle, self._ctl_addr, self._events = h, addr, events
        self._c_latest = ctypes.c_uint64.from_address(addr + CTL_LATEST)
        self._c_gen = ctypes.c_uint32.from_address(addr + CTL_GENERATION)
        self._freq = ctypes.c_uint64.from_address(addr + CTL_QPC_FREQ).value
        self._register()
        self._last_index = self._c_latest.value
        self.last_error = ""
        return True

    _counter = 0

    def _register(self):
        DepthReader._counter += 1
        pid = kernel32.GetCurrentProcessId()
        self._my_id = (pid << 32) | (DepthReader._counter & 0xFFFFFFFF)
        now = kernel32.GetTickCount64()
        start = pid % MAX_READERS
        chosen = start
        for i in range(MAX_READERS):
            idx = (start + i) % MAX_READERS
            base = self._ctl_addr + CTL_READERS + idx * READER_STRIDE
            rid = ctypes.c_uint64.from_address(base).value
            hb = ctypes.c_uint64.from_address(base + 8).value
            if rid == 0 or now - hb > READER_TIMEOUT_MS * 2:
                chosen = idx
                break
        self._entry_addr = self._ctl_addr + CTL_READERS + chosen * READER_STRIDE
        self._c_hb_id = ctypes.c_uint64.from_address(self._entry_addr)
        self._c_hb_ms = ctypes.c_uint64.from_address(self._entry_addr + 8)
        self._heartbeat()

    def _heartbeat(self):
        if self._entry_addr:
            self._c_hb_id.value = self._my_id
            self._c_hb_ms.value = kernel32.GetTickCount64()

    def _unregister(self):
        if self._entry_addr and self._ctl_addr and self._c_hb_id.value == self._my_id:
            self._c_hb_ms.value = 0
            self._c_hb_id.value = 0
        self._entry_addr = 0

    def _ensure_mapping(self, generation: int) -> Optional[_DataMapping]:
        m = self._map
        if m is not None and m.generation == generation:
            return m
        h = kernel32.OpenFileMappingW(FILE_MAP_READ, False, DATA_NAME_FMT.format(generation))
        if not h:
            return None
        addr = kernel32.MapViewOfFile(h, FILE_MAP_READ, 0, 0, 0)
        if not addr:
            kernel32.CloseHandle(h)
            return None
        try:
            m = _DataMapping(h, addr, generation)
        except OSError:
            _Guard(h, addr)
            return None
        self._map = m
        return m

    def _snapshot(self, min_exclusive: int):
        for _ in range(16):
            latest = self._c_latest.value
            if latest == 0 or latest <= min_exclusive:
                return None
            m = self._ensure_mapping(self._c_gen.value)
            if m is None:
                return None
            slot_off = m.slots_offset + (latest % m.slot_count) * m.slot_stride
            s1, idx, ts, pub = struct.unpack_from(SLOT_FMT, m.buf, slot_off)
            if (s1 & 1) or idx != latest:
                continue
            return m, slot_off, s1, idx, ts, pub
        return None

    def _wait_newer(self, deadline: float) -> bool:
        ev = self._events[(self._last_index + 1) & 1]
        while True:
            if self._c_latest.value > self._last_index:
                return True
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return False
            kernel32.WaitForSingleObject(ev, max(1, min(5, int(remaining * 1000 + 0.999))))
            self._heartbeat()

    def _make_frame(self, m, slot_off, s1, idx, ts, pub, copy):
        off = slot_off + SLOT_HEADER_BYTES
        h, w = m.height, m.width
        if m.layout != "Float16" or m.stride % 2 or m.stride < w * 2:
            return None
        pix = np.frombuffer(m.buf, np.float16, h * (m.stride // 2), off).reshape(h, m.stride // 2)[:, :w]
        seq_view = ctypes.c_uint64.from_address(m.addr + slot_off)

        def still_valid():
            return seq_view.value == s1

        if copy:
            pix = pix.copy()
            if not still_valid():
                return None
        else:
            pix.flags.writeable = False
        f = DepthFrame()
        f.pixels = pix
        f.width, f.height, f.format, f.layout = w, h, m.format, m.layout
        f.frame_index, f.timestamp_qpc, f.publish_qpc = idx, ts, pub
        f._check = None if copy else still_valid
        f._reader = self
        return f

    def _acquire(self, only_new: bool, timeout_ms: int, copy: bool) -> Optional[DepthFrame]:
        if not self.connected():
            now = time.perf_counter()
            if now - self._last_reconnect >= 0.25:
                self._last_reconnect = now
                self._connect()
            if not self.connected():
                time.sleep(min(timeout_ms, 50) / 1000.0)
                return None
        self._heartbeat()
        deadline = time.perf_counter() + (timeout_ms if only_new else 5) / 1000.0
        while True:
            if only_new and not self._wait_newer(deadline):
                return None
            snap = self._snapshot(self._last_index if only_new else 0)
            if snap is not None:
                frame = self._make_frame(*snap, copy)
                if frame is not None:
                    self._last_index = frame.frame_index
                    return frame
            elif not only_new:
                return None
            if time.perf_counter() >= deadline:
                return None
            time.sleep(0)