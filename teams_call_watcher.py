"""
Local Teams-call detection for macOS — no calendar, no Graph API, no admin
consent. Teams streams call audio into its "Microsoft Teams Audio" loopback
device only while a call is active; CoreAudio's DeviceIsRunningSomewhere
property tells us when any process is using that device.

Usage:
    from teams_call_watcher import device_is_running, find_device_id
    dev = find_device_id("Microsoft Teams Audio")
    in_call = device_is_running(dev)
"""

import ctypes
import ctypes.util
import logging
import struct

logger = logging.getLogger("teams-call-watcher")

_ca = ctypes.CDLL(ctypes.util.find_library("CoreAudio"))

# AudioObjectPropertyAddress selectors (FourCC big-endian)
def _fourcc(s: str) -> int:
    return struct.unpack(">I", s.encode())[0]

K_DEVICES = _fourcc("dev#")          # kAudioHardwarePropertyDevices
K_NAME = _fourcc("lnam")             # kAudioObjectPropertyName (CFString)
K_RUNNING = _fourcc("gone")          # kAudioDevicePropertyDeviceIsRunningSomewhere
K_SCOPE_GLOBAL = _fourcc("glob")
K_ELEMENT_MAIN = 0
SYSTEM_OBJECT = 1                    # kAudioObjectSystemObject


class _PropertyAddress(ctypes.Structure):
    _fields_ = [("mSelector", ctypes.c_uint32),
                ("mScope", ctypes.c_uint32),
                ("mElement", ctypes.c_uint32)]


def _addr(selector):
    return _PropertyAddress(selector, K_SCOPE_GLOBAL, K_ELEMENT_MAIN)


def _get_data(obj_id, selector, buf):
    size = ctypes.c_uint32(ctypes.sizeof(buf))
    addr = _addr(selector)
    err = _ca.AudioObjectGetPropertyData(
        ctypes.c_uint32(obj_id), ctypes.byref(addr), 0, None,
        ctypes.byref(size), ctypes.byref(buf))
    if err != 0:
        raise OSError(f"CoreAudio error {err} for selector {selector:#x}")
    return size.value


def _device_name(dev_id) -> str:
    cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
    ref = ctypes.c_void_p()
    _get_data(dev_id, K_NAME, ref)
    if not ref.value:
        return ""
    buf = ctypes.create_string_buffer(256)
    cf.CFStringGetCString(ref, buf, 256, 0x08000100)  # UTF-8
    cf.CFRelease(ref)
    return buf.value.decode("utf-8", "replace")


def list_devices() -> list[tuple[int, str]]:
    """All audio devices as (id, name)."""
    size = ctypes.c_uint32()
    addr = _addr(K_DEVICES)
    _ca.AudioObjectGetPropertyDataSize(
        ctypes.c_uint32(SYSTEM_OBJECT), ctypes.byref(addr), 0, None,
        ctypes.byref(size))
    count = size.value // 4
    ids = (ctypes.c_uint32 * count)()
    _get_data(SYSTEM_OBJECT, K_DEVICES, ids)
    out = []
    for dev in ids:
        try:
            out.append((dev, _device_name(dev)))
        except OSError:
            continue
    return out


def find_device_id(name_substring: str) -> int | None:
    needle = name_substring.lower()
    for dev, name in list_devices():
        if needle in name.lower():
            return dev
    return None


def device_is_running(dev_id: int) -> bool:
    """True when any process is actively streaming on the device
    (for the Teams loopback device: true only during a call)."""
    val = ctypes.c_uint32(0)
    _get_data(dev_id, K_RUNNING, val)
    return bool(val.value)


if __name__ == "__main__":
    import sys
    target = sys.argv[1] if len(sys.argv) > 1 else "Microsoft Teams Audio"
    dev = find_device_id(target)
    if dev is None:
        print(f"device not found: {target}")
        sys.exit(1)
    print(f"{target}: id={dev} running={device_is_running(dev)}")
