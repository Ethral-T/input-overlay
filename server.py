"""Input Overlay server.

Captures global keyboard, mouse and controller input on Windows and Linux and
streams it over a WebSocket to the overlay page (overlay/index.html), which is
meant to be loaded as an OBS Browser Source. Controllers are read through SDL3,
the GameCube adapter and Switch 2 Pro readers (both via libusb) and XInput.

Messages (JSON, server -> overlay):
  {"v": "<build id>"}           sent first on connect; overlays reload themselves if it changed
  {"reload": 1}                 presets or settings changed; overlays re-read them
  {"k": [vk, 1|0]}              key down / up (Windows virtual-key code)
  {"m": [button, 1|0]}          mouse button: left right middle x1 x2
  {"d": [dx, dy]}               raw mouse movement since last flush
  {"s": [dx, dy]}               scroll wheel ticks
  {"p": [{...}, ...]}           gamepad states, one per connected controller ([] when none is connected), each with these fields:
      c   always 1 (a controller that disconnects is simply left out of the list)
      b   buttons as an XInput bitmask
      x   extra SDL buttons (misc, paddles, touchpad click ...) as a bitmask, bit = SDL index - 15
      r   raw joystick buttons as a bitmask (debugging)
      t   touchpads: [[down, x 0..1, y 0..1, pressure], ...]
      ty  SDL gamepad type number
      nm  controller name
      lt, rt          triggers 0..255
      lx, ly, rx, ry  sticks -32767..32767 (y up)
      g   [pitch, yaw, roll] in rad/s, only when the pad reports a gyroscope
"""
import argparse
import asyncio
import collections
import contextlib
import ctypes
import errno
import hmac
import ipaddress
import json
import os
import re
import secrets
import select
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from ctypes import wintypes as wt
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
from aiohttp import web, WSMsgType

import config
import themes
from version import VERSION
from gcadapter import GcAdapterBackend
from switch2 import Switch2ProBackend

BASE = config.BASE
ROOT = BASE / "overlay"
# Changes whenever the bundled overlay files change; overlays reload themselves when it differs from the one they loaded with.
BUILD_ID = str(int(max((f.stat().st_mtime for f in ROOT.rglob("*") if f.is_file()), default=0)))


# --------------------------------------------------------------------------
# Event plumbing: worker threads -> asyncio loop -> websocket clients
# --------------------------------------------------------------------------
class Hub:
    def __init__(self):
        self.loop = None
        self.queue = None
        self.clients = {}                 # websocket -> the queue of messages waiting to go to it
        self.pad_state = None
        self._dx = self._dy = 0
        self._lock = threading.Lock()

    def emit(self, msg):
        if self.loop:
            self.loop.call_soon_threadsafe(self.queue.put_nowait, json.dumps(msg, separators=(",", ":")))

    def add_motion(self, dx, dy):
        with self._lock:
            self._dx += dx
            self._dy += dy

    def take_motion(self):
        with self._lock:
            d = (self._dx, self._dy)
            self._dx = self._dy = 0
        return d


hub = Hub()


# pynput is the Windows hook. On Linux its XRecord listener only sees keys this
# process injects, so the Linux path uses XInput2 instead (see linux_input_thread).
if sys.platform == "win32":
    from pynput import keyboard, mouse


# --------------------------------------------------------------------------
# Keyboard + mouse buttons/scroll
# --------------------------------------------------------------------------
# X11 keysyms for the keys whose Windows virtual-key code is not the ASCII value.
# Letters and digits use the character (Windows VK for "A" is 65, not the keysym).
_XSYM_VK = {
    0xFF08: 8, 0xFF09: 9, 0xFF0D: 13, 0xFF1B: 27, 0xFF13: 19, 0xFF14: 145,
    0xFF50: 36, 0xFF51: 37, 0xFF52: 38, 0xFF53: 39, 0xFF54: 40, 0xFF55: 33, 0xFF56: 34, 0xFF57: 35,
    0xFF61: 44, 0xFF63: 45, 0xFF67: 93, 0xFF7F: 144, 0xFFFF: 46,
    0xFFE1: 160, 0xFFE2: 161, 0xFFE3: 162, 0xFFE4: 163, 0xFFE5: 20,
    0xFFE9: 164, 0xFFEA: 165, 0xFE03: 165, 0xFFEB: 91, 0xFFEC: 92,
}
_XSYM_VK.update({0xFFBE + i: 112 + i for i in range(12)})   # F1..F12
# Keypad. XKB stores navigation on level 1 and the digit on level 2; Num Lock picks the level.
_XSYM_VK.update({
    0xFF8D: 269,                                                   # KP_Enter -> the overlay's own numpad Enter code
    0xFF95: 36, 0xFF96: 37, 0xFF97: 38, 0xFF98: 39, 0xFF99: 40,   # Home Left Up Right Down
    0xFF9A: 33, 0xFF9B: 34, 0xFF9C: 35, 0xFF9D: 12,               # PgUp PgDn End Clear (numpad 5)
    0xFF9E: 45, 0xFF9F: 46,                                        # Insert Delete
    0xFFAA: 106, 0xFFAB: 107, 0xFFAC: 108, 0xFFAD: 109, 0xFFAE: 110, 0xFFAF: 111,
})
_XSYM_VK.update({0xFFB0 + i: 96 + i for i in range(10)})           # KP_0..KP_9
# Level 1 of a keypad key (num lock off) and level 2 (num lock on).
_KP_NAV = {0xFF95, 0xFF96, 0xFF97, 0xFF98, 0xFF99, 0xFF9A, 0xFF9B, 0xFF9C, 0xFF9D, 0xFF9E, 0xFF9F}
_KP_NUMBER = set(range(0xFFB0, 0xFFBA)) | {0xFFAE}
_CHAR_VK = {
    " ": 32, "`": 192, "-": 189, "=": 187, "[": 219, "]": 221, "\\": 220,
    ";": 186, "'": 222, ",": 188, ".": 190, "/": 191,
}


def _linux_vk(keysym, char):
    """Windows virtual-key code for an X11 keysym / typed character."""
    if char and len(char) == 1:
        if "a" <= char <= "z" or "A" <= char <= "Z":
            return ord(char.upper())
        if "0" <= char <= "9":
            return ord(char)
        if char in _CHAR_VK:
            return _CHAR_VK[char]
    if not isinstance(keysym, int):
        return None
    if keysym in _XSYM_VK:
        return _XSYM_VK[keysym]
    if 0x20 <= keysym <= 0x7E:
        return _linux_vk(None, chr(keysym))
    return None


def vk_of(key):
    """Windows virtual-key code from a pynput key. The Windows hooks are the only caller;
    on Linux the XInput2 thread resolves keysyms with _linux_vk instead."""
    vk = getattr(key, "vk", None)
    if vk is None:
        vk = getattr(getattr(key, "value", None), "vk", None)
    return vk


_down_keys = set()
_down_buttons = set()
# X keycode -> the virtual-key emitted on press. The release uses this rather
# than the modifiers at release time, so a Num Lock or Shift change in between
# cannot leave the pressed key lit.
_held_keycodes = {}
# Numpad Enter is the same virtual key as the main Enter (VK_RETURN), told apart only by the hook's "extended key" flag. pynput hands that flag
# to kb_filter on the hook's thread, but calls on_press / on_release later on its own thread, so one shared variable could belong to a newer event
# (an arrow key typed in between, say) and a plain Enter would be taken for numpad Enter. Instead every Return event queues its own flag, and
# the next Return press or release takes it back off, in the same order.
_return_flags = collections.deque(maxlen=64)


def kb_filter(msg, data):
    """Runs on the hook's thread for every key event, just before pynput queues it: note whether a Return key is the extended (numpad) one."""
    if data.vkCode == 13:
        _return_flags.append(bool(data.flags & 1))       # LLKHF_EXTENDED
    return True


def _vk(key):
    vk = vk_of(key)
    if vk == 13:                                         # main Enter stays 13; numpad Enter is the overlay's own code 269
        return 269 if (_return_flags.popleft() if _return_flags else False) else 13
    return vk


def on_press(key):
    vk = _vk(key)
    if vk is None or vk in _down_keys:  # ignore auto-repeat
        return
    _down_keys.add(vk)
    hub.emit({"k": [vk, 1]})


def on_release(key):
    vk = _vk(key)
    if vk is None:
        return
    _down_keys.discard(vk)
    hub.emit({"k": [vk, 0]})


def on_click(x, y, button, pressed):
    hub.emit({"m": [button.name, 1 if pressed else 0]})


def on_scroll(x, y, dx, dy):
    hub.emit({"s": [dx, dy]})


# --------------------------------------------------------------------------
# Raw mouse movement (Windows Raw Input) - keeps working when a game locks and
# recentres the cursor, unlike reading cursor position.
# --------------------------------------------------------------------------
def _parse_xi_raw_motion(data):
    """(sourceid, x, y) from an XI_RawMotion generic-event payload, or None.

    `data` is the event bytes after the 10-byte generic-event header. Axes 0 and 1
    are the pointer's X and Y. The raw (unaccelerated) values are used.
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) < 22:
        return None
    _device, _time, _detail, source, vlen, _flags = struct.unpack_from("<HIIHHI", data, 0)
    off = 22
    if vlen < 1 or len(data) < off + 4 * vlen:
        return None
    mask = 0
    for i in range(vlen):
        mask |= struct.unpack_from("<I", data, off)[0] << (32 * i)
        off += 4
    n = mask.bit_count()
    if n == 0 or len(data) < off + n * 16:
        return None
    raw_at = off + n * 8                                 # axis values, then the raw values

    def fp3232(o):
        integ, frac = struct.unpack_from("<iI", data, o)
        return integ + frac / 4294967296

    vals = {}
    bit_i = 0
    for bit in range(vlen * 32):
        if mask & (1 << bit):
            vals[bit] = fp3232(raw_at + bit_i * 8)
            bit_i += 1
            if bit_i >= n:
                break
    if 0 not in vals or 1 not in vals:
        return None
    return source, vals[0], vals[1]


def _pointer_kind(dev, valuator_class):
    """'absolute', 'xtest', or 'relative'.

    XIModeAbsolute valuators are coordinates (a tablet or a touchscreen).
    A relative-mode device sends deltas, including a real mouse whose valuator
    happens to read back as the cursor position under Xorg. Treating that
    valuator as a coordinate turned the next delta into a jump across the screen.

    XTEST is the one relative-mode device that sends both. An absolute XTest
    move carries the cursor coordinate; a relative XTest move carries the delta.
    The device name is not enough to decide which, and neither is the valuator
    value at startup, so each XTEST sample is split later.
    """
    axes = {}
    for item in dev.classes:
        if getattr(item, "type", None) == valuator_class and getattr(item, "number", None) in (0, 1):
            axes[item.number] = item
    if 0 not in axes or 1 not in axes:
        return "relative"
    if axes[0].mode == 1 and axes[1].mode == 1:          # XIModeAbsolute
        return "absolute"
    if "XTEST" in (getattr(dev, "name", "") or ""):
        return "xtest"
    return "relative"


def _position_delta(source, x, y, last):
    """Pixel change of an absolute valuator. The first sample is only a baseline.

    The numbers are device coordinates. A tablet's range is not the screen size,
    so a sample past the edge of the monitor is still a real move.
    """
    prev = last.get(source)
    last[source] = (x, y)
    if prev is None:
        return 0.0, 0.0
    return x - prev[0], y - prev[1]


def _clamp_screen(x, y, width, height):
    """Cursor position after the server clamps a coordinate into the screen."""
    cx = 0 if x < 0 else (width - 1 if x >= width else int(round(x)))
    cy = 0 if y < 0 else (height - 1 if y >= height else int(round(y)))
    return cx, cy


def _offscreen(x, y, width, height):
    return x < 0 or y < 0 or x >= width or y >= height


def _xtest_absolute(samples, origin, width, height):
    """Deltas if every sample is a cursor coordinate, and the cursor that ends on."""
    prev = origin
    deltas = []
    for x, y in samples:
        end = _clamp_screen(x, y, width, height)
        if _offscreen(x, y, width, height):
            deltas.append((0, 0))
        else:
            deltas.append((end[0] - prev[0], end[1] - prev[1]))
        prev = end
    return deltas, prev


def _xtest_relative_end(samples, origin, width, height):
    """Where the cursor ends if every sample is a delta."""
    pos = origin
    for x, y in samples:
        pos = _clamp_screen(pos[0] + x, pos[1] + y, width, height)
    return pos


def _xtest_deltas(samples, origin, pointer, width, height):
    """Deltas for one batch of XTEST samples, and the cursor to remember.

    The raw event does not say whether a sample is a coordinate or a delta, and
    the two are not the same number: a relative +40,+8 while the cursor is at
    (2, 0) arrives as (40, 8), not (42, 8). A sample that lands on the cursor is
    a coordinate. A sample past the edge of the screen, while the cursor sits on
    that edge, is the corner clamp (XTEST reports -1, or a point past the far
    edge, and the cursor stays put). Subtracting that sample from an older
    cursor is the jump a 1px nudge used to cause, so the clamp contributes no
    delta and the remembered cursor becomes the real one.

    Several samples can be waiting, and the cursor has already moved through all
    of them. Each sample is then either a coordinate or a delta. The combination
    that starts at `origin` and finishes on `pointer` is the one that happened;
    a coordinate is preferred when both readings fit, which is also what a
    relative move from the origin looks like, and both readings give the same
    delta in that case. One delta is returned per sample, including a long
    drag: a coordinate batch is never summed by treating the positions as deltas.
    """
    px, py = int(round(pointer[0])), int(round(pointer[1]))
    ox, oy = int(round(origin[0])), int(round(origin[1]))
    if not samples:
        return [], (px, py)
    # A coordinate reading of the whole batch. Checked first, for any length:
    # a drag of dozens of samples is all coordinates, and searching every mix
    # of coordinate and delta is not possible once the batch is long. The
    # per-sample deltas sum to the pointer movement. An off-screen sample
    # (the corner clamp) contributes nothing.
    absolute, abs_end = _xtest_absolute(samples, (ox, oy), width, height)
    if abs_end == (px, py):
        return absolute, (px, py)
    if _xtest_relative_end(samples, (ox, oy), width, height) == (px, py):
        return [(x, y) for x, y in samples], (px, py)
    if len(samples) > 12:
        # Neither pure reading lands on the cursor. Passing the coordinates
        # through as deltas is how a long drag turned into tens of thousands
        # of pixels, so this batch contributes nothing rather than that.
        return [(0, 0)] * len(samples), (px, py)

    chosen = []

    def walk(index, pos, path):
        if chosen:
            return
        if index == len(samples):
            if pos == (px, py):
                chosen.append(list(path))
            return
        x, y = samples[index]
        end = _clamp_screen(x, y, width, height)
        path.append(("abs", x, y, end))
        walk(index + 1, end, path)
        path.pop()
        if chosen:
            return
        moved = _clamp_screen(pos[0] + x, pos[1] + y, width, height)
        path.append(("rel", x, y, moved))
        walk(index + 1, moved, path)
        path.pop()

    walk(0, (ox, oy), [])
    if not chosen:
        return [(x, y) for x, y in samples], (px, py)
    deltas = []
    prev = (ox, oy)
    for kind, x, y, end in chosen[0]:
        if kind == "rel":
            deltas.append((x, y))
        elif _offscreen(x, y, width, height):
            deltas.append((0, 0))
        else:
            deltas.append((end[0] - prev[0], end[1] - prev[1]))
        prev = end
    return deltas, (px, py)


def _numlock_mask(display):
    """Modifier bit for Num Lock, or 0 when the keymap has no such key."""
    code = display.keysym_to_keycode(0xFF7F)
    if not code:
        return 0
    for index, codes in enumerate(display.get_modifier_mapping()):
        if code in codes:
            return 1 << index
    return 0


def _keysym_for_keycode(display, keycode, numlock, shift):
    """Keysym for a keycode, honouring the keypad's Num Lock / Shift levels.

    XKB's KEYPAD type puts navigation on level 1 and the digit on level 2.
    Num Lock selects level 2, and Shift swaps the two, matching Windows.
    """
    sym0 = display.keycode_to_keysym(keycode, 0) or 0
    sym1 = display.keycode_to_keysym(keycode, 1) or 0
    if sym0 in _KP_NAV and sym1 in _KP_NUMBER and (numlock != shift):
        return sym1
    return sym0


def _release_held_input():
    """Key-up and button-up for everything still held, so a dropped connection can't leave keys lit."""
    _held_keycodes.clear()
    for vk in list(_down_keys):
        _down_keys.discard(vk)
        hub.emit({"k": [vk, 0]})
    for name in list(_down_buttons):
        _down_buttons.discard(name)
        hub.emit({"m": [name, 0]})


# XInput2 button numbers. 4/5 (and 6/7) are the scroll wheel, not real buttons.
_XI_BUTTONS = {1: "left", 2: "middle", 3: "right", 8: "x1", 9: "x2"}
_XI_SCROLL = {4: (0, 1), 5: (0, -1), 6: (-1, 0), 7: (1, 0)}


def _xi_detail(data):
    """Keycode or button number from an XI raw-event payload, or None."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 10:
        return None
    return struct.unpack_from("<I", data, 6)[0]


def _linux_devices(display, root, xinput):
    """Slave keyboards and pointers, and how each pointer reports motion.

    Masters are left out: a master repeats every slave event. Floating slaves
    (not attached to a seat) are included. The masks are returned and not
    selected yet, so a rescan can compare them with the current set first.
    `absolute` devices send coordinates. `xtest` is the virtual pointer, which
    has to be split per sample. Every other pointer sends deltas.
    """
    info = display.xinput_query_device(xinput.AllDevices)
    pos = root.query_pointer()
    pointer_mask = xinput.RawMotionMask | xinput.RawButtonPressMask | xinput.RawButtonReleaseMask
    key_mask = xinput.RawKeyPressMask | xinput.RawKeyReleaseMask
    pointers, keyboards, absolute, xtest, masks = [], [], set(), set(), []
    for dev in info.devices:
        if not dev.enabled:
            continue
        classes = {getattr(item, "type", None) for item in dev.classes}
        floating_key = dev.use == xinput.FloatingSlave and xinput.KeyClass in classes and xinput.ValuatorClass not in classes
        floating_ptr = dev.use == xinput.FloatingSlave and xinput.ValuatorClass in classes
        if dev.use == xinput.SlaveKeyboard or floating_key:
            keyboards.append(dev.deviceid)
            masks.append((dev.deviceid, key_mask))
        elif dev.use == xinput.SlavePointer or floating_ptr:
            pointers.append(dev.deviceid)
            masks.append((dev.deviceid, pointer_mask))
            kind = _pointer_kind(dev, xinput.ValuatorClass)
            if kind == "absolute":
                absolute.add(dev.deviceid)
            elif kind == "xtest":
                xtest.add(dev.deviceid)
    if not masks:
        return None
    return {
        "pointers": pointers, "keyboards": keyboards, "absolute": absolute, "xtest": xtest,
        "masks": masks, "width": display.screen().width_in_pixels,
        "height": display.screen().height_in_pixels, "seed": (pos.root_x, pos.root_y),
    }


def _select_linux_devices(display, root, xinput):
    """Choose the current slaves and select their raw events."""
    found = _linux_devices(display, root, xinput)
    if not found:
        return None
    root.xinput_select_events(found["masks"])
    display.flush()
    return found


# How often to look for keyboards and mice that were plugged in. Short enough
# that a hotplug is noticed while keys are still being held.
_DEVICE_SCAN_S = 1.5
# A remote-desktop drag can queue far more than a dozen motion events before
# this process reads them. They have to be classified together: the cursor
# read afterwards is the cursor after every event still waiting.
_EVENT_BATCH = 4096


def _x_socket_ready(display, timeout):
    """True when an X event is waiting. A timeout means the caller should rescan devices."""
    if display.pending_events():
        return True
    return bool(select.select([display], [], [], timeout)[0])


def _batch_has_xtest(events, xinput, xtest_ids):
    """True when a queued event is raw motion from the XTEST pointer."""
    if not xtest_ids:
        return False
    for event in events:
        if getattr(event, "evtype", None) != xinput.RawMotion:
            continue
        parsed = _parse_xi_raw_motion(getattr(event, "data", b""))
        if parsed and parsed[0] in xtest_ids:
            return True
    return False


def _shift_keycodes(display):
    """Keycodes that are Shift. Modifier index 0 is Shift on the standard map."""
    mapping = display.get_modifier_mapping()
    if not mapping:
        return set()
    return {code for code in mapping[0] if code}


def _keycode_is_down(keymap, code):
    """True when query_keymap()'s bit vector says this keycode is held."""
    if code < 0 or code // 8 >= len(keymap):
        return False
    return bool(keymap[code // 8] & (1 << (code % 8)))


def _shifts_held(display, shift_codes):
    """Shift keycodes that are down right now. Left and right are separate bits."""
    keymap = display.query_keymap()
    return {code for code in shift_codes if _keycode_is_down(keymap, code)}


def _linux_input_session(display, xinput, X):
    """Read one X connection until it drops. Raises ConnectionClosedError when the server goes away."""
    display.xinput_query_version()
    root = display.screen().root
    display._overlay_ready = True
    num_mask = _numlock_mask(display)
    numlock_code = display.keysym_to_keycode(0xFF7F) or 0
    shift_codes = _shift_keycodes(display)
    # Num Lock and Shift are tracked from the events themselves. query_pointer()
    # is the live mask, so a Shift release already sitting in the queue would
    # otherwise change which keypad key the press maps to.
    mask = root.query_pointer().mask
    held_shifts = _shifts_held(display, shift_codes)
    mods = {"shift": bool(held_shifts), "shifts": held_shifts, "numlock": bool(mask & num_mask)}
    # The cursor, for XTEST only. An absolute device is not seeded from the mouse:
    # its own first sample is the baseline.
    last = {}
    selected = None
    announced = False
    none_logged = False
    last_scan = 0.0

    def remember(fresh):
        """Keep XTEST's cursor and drop devices that left. Does not select events."""
        nonlocal selected
        if not fresh:
            selected = None
            return
        for source in fresh["xtest"]:
            if source not in last:
                last[source] = fresh["seed"]
        keep = set(fresh["xtest"]) | set(fresh["absolute"])
        for source in list(last):
            if source not in keep:
                last.pop(source, None)
        selected = fresh

    def emit_motion(dx, dy):
        if dx or dy:
            hub.add_motion(int(round(dx)), int(round(dy)))

    def dispatch(events, pointer):
        """Handle a batch of events. `pointer` is the cursor after the batch, if an XTEST move was in it."""
        if not selected:
            return
        grouped = {}
        for index, event in enumerate(events):
            if getattr(event, "evtype", None) != xinput.RawMotion:
                continue
            parsed = _parse_xi_raw_motion(getattr(event, "data", b""))
            if not parsed or parsed[0] not in selected["xtest"]:
                continue
            grouped.setdefault(parsed[0], []).append((index, parsed[1], parsed[2]))
        xtest_at = {}
        if pointer is not None:
            width, height = selected["width"], selected["height"]
            for source, items in grouped.items():
                origin = last.get(source, pointer)
                deltas, new_origin = _xtest_deltas([(x, y) for _, x, y in items], origin, pointer, width, height)
                last[source] = new_origin
                # Every XTEST sample is consumed here. One that was left out used
                # to be read as a relative delta, so a coordinate became a jump.
                for index, _x, _y in items:
                    xtest_at[index] = (0, 0)
                for (index, _x, _y), (dx, dy) in zip(items, deltas):
                    xtest_at[index] = (dx, dy)
        for index, event in enumerate(events):
            if not selected:
                return
            try:
                _dispatch_one(display, root, xinput, X, event, index, xtest_at, selected, mods,
                              shift_codes, numlock_code, last, emit_motion, remember)
            except Exception as exc:  # noqa: BLE001 - one bad event must not stop capture
                if type(exc).__name__ == "ConnectionClosedError":
                    raise
                print(f"[input] event dropped ({type(exc).__name__}: {exc})")

    while True:
        # Plugged-in keyboards and mice show up on this timer, including while
        # keys are still arriving. XI_HierarchyChanged is the event meant for
        # that, but selecting its mask is a BadValue here and python-xlib then
        # closes the connection, so the device list is polled instead. Masks are
        # only rewritten when a keyboard or pointer actually appeared or left.
        now = time.monotonic()
        remaining = _DEVICE_SCAN_S - (now - last_scan)
        due = remaining <= 0
        ready = _x_socket_ready(display, 0 if due else remaining)
        if due or not ready:
            fresh = _linux_devices(display, root, xinput)
            last_scan = time.monotonic()
            if not fresh:
                remember(None)
                if not none_logged:
                    print("[input] no input devices; keyboard and mouse disabled")
                    none_logged = True
            else:
                none_logged = False
                ids = (set(fresh["keyboards"]), set(fresh["pointers"]))
                prev = None if selected is None else (set(selected["keyboards"]), set(selected["pointers"]))
                if ids != prev:
                    root.xinput_select_events(fresh["masks"])
                    display.flush()
                    if announced:
                        print(f"[input] devices changed ({len(fresh['keyboards'])} keyboard(s), "
                              f"{len(fresh['pointers'])} pointer(s))")
                    else:
                        print(f"[input] XInput2 ({len(fresh['keyboards'])} keyboard(s), "
                              f"{len(fresh['pointers'])} pointer(s), "
                              f"{len(fresh['absolute'])} absolute, {len(fresh['xtest'])} XTEST)")
                        announced = True
                remember(fresh)
            if not ready:
                # Nothing is queued, so the server's mask matches the events already
                # handled, and a warp that produced no raw event can be caught up.
                # Skipped while events are waiting: the cursor would then be ahead
                # of samples we have not read yet.
                if fresh and not display.pending_events():
                    px, py = fresh["seed"]
                    for source in fresh["xtest"]:
                        prev_xy = last.get(source)
                        if prev_xy is None or abs(prev_xy[0] - px) > 2 or abs(prev_xy[1] - py) > 2:
                            last[source] = (px, py)
                    live = root.query_pointer().mask
                    held = _shifts_held(display, shift_codes)
                    if not display.pending_events():
                        mods["shifts"] = held
                        mods["shift"] = bool(held)
                        mods["numlock"] = bool(live & num_mask)
                continue
        if not selected:
            # A readable socket with no device selected has nothing we can use.
            # Drain one event so a surprise doesn't turn into a tight loop.
            if ready or display.pending_events() or _x_socket_ready(display, 0):
                display.next_event()
            continue
        events = [display.next_event()]
        while len(events) < _EVENT_BATCH and (display.pending_events() or _x_socket_ready(display, 0)):
            events.append(display.next_event())
        pointer = None
        if _batch_has_xtest(events, xinput, selected["xtest"]):
            # The cursor distinguishes an XTEST coordinate from an XTEST delta.
            # A real mouse never takes this round trip.
            pos = root.query_pointer()
            while len(events) < _EVENT_BATCH and display.pending_events():
                events.append(display.next_event())
            pointer = (pos.root_x, pos.root_y)
        dispatch(events, pointer)


def _dispatch_one(display, root, xinput, X, event, index, xtest_at, selected, mods, shift_codes, numlock_code, last, emit_motion, remember):
    """One raw event. The input loop catches a failure here so capture keeps running."""
    evtype = getattr(event, "evtype", None)
    if evtype == xinput.HierarchyChanged:
        fresh = _linux_devices(display, root, xinput)
        if fresh:
            root.xinput_select_events(fresh["masks"])
            display.flush()
        remember(fresh)
        return
    if index in xtest_at:
        emit_motion(*xtest_at[index])
        return
    data = getattr(event, "data", b"")
    if evtype == xinput.RawMotion:
        parsed = _parse_xi_raw_motion(data)
        if not parsed or not selected:
            return
        source, x, y = parsed
        if source in selected["absolute"]:
            dx, dy = _position_delta(source, x, y, last)
        else:
            dx, dy = x, y
        emit_motion(dx, dy)
        return
    if evtype in (xinput.RawKeyPress, xinput.RawKeyRelease):
        _dispatch_key(display, xinput, X, data, evtype, mods, shift_codes, numlock_code)
    elif evtype in (xinput.RawButtonPress, xinput.RawButtonRelease):
        _dispatch_button(xinput, data, evtype)


def _dispatch_key(display, xinput, X, data, evtype, mods, shift_codes, numlock_code):
    """Key up or down. Shift and Num Lock are applied after this event's lookup."""
    detail = _xi_detail(data)
    if detail is None:
        return
    down = evtype == xinput.RawKeyPress
    if not (down and detail in _held_keycodes):   # auto-repeat keeps the original vk
        if not down and detail in _held_keycodes:
            vk = _held_keycodes.pop(detail)
        else:
            keysym = _keysym_for_keycode(display, detail, mods["numlock"], mods["shift"])
            vk = None if keysym in (None, 0, X.NoSymbol) else _linux_vk(keysym, None)
            if down and vk is not None:
                _held_keycodes[detail] = vk
        if vk is not None:
            if down:
                if vk not in _down_keys:
                    _down_keys.add(vk)
                    hub.emit({"k": [vk, 1]})
            else:
                _down_keys.discard(vk)
                hub.emit({"k": [vk, 0]})
        if detail in shift_codes:
            # Left and right are tracked on their own. Releasing one must not
            # clear Shift while the other is still held.
            if down:
                mods["shifts"].add(detail)
            else:
                mods["shifts"].discard(detail)
            mods["shift"] = bool(mods["shifts"])
        elif numlock_code and detail == numlock_code and down:
            mods["numlock"] = not mods["numlock"]


def _dispatch_button(xinput, data, evtype):
    detail = _xi_detail(data)
    if detail in _XI_SCROLL:
        if evtype == xinput.RawButtonPress:
            hub.emit({"s": list(_XI_SCROLL[detail])})
        return
    name = _XI_BUTTONS.get(detail)
    if not name:
        return
    down = evtype == xinput.RawButtonPress
    if down:
        _down_buttons.add(name)
    else:
        _down_buttons.discard(name)
    hub.emit({"m": [name, 1 if down else 0]})


def linux_input_thread():
    """Keyboard, buttons, scroll and raw pointer motion via XInput2.

    This is the Linux counterpart of the Windows low-level hooks and Raw Input.
    If the X server disappears the held keys and buttons are released and the
    thread connects again, backing off so a dead display is not polled in a loop.
    """
    try:
        from Xlib import X, display, error
        from Xlib.ext import xinput
    except Exception as e:  # noqa: BLE001 - python-xlib is the Linux extra
        print(f"[input] XInput unavailable; keyboard and mouse disabled ({e})")
        return
    delay = 0.5
    told_user = False
    while True:
        try:
            connection = display.Display()
        except (error.DisplayError, OSError) as e:
            # DisplayNameError (an empty or nonsense DISPLAY) is a DisplayError,
            # not a DisplayConnectionError, so it used to escape as a traceback.
            # Say it once; a dead display should not fill the log.
            if not told_user:
                print(f"[input] no X display ({e}); retrying in {delay:.1f}s")
                told_user = True
            time.sleep(delay)
            delay = min(delay * 2, 5.0)
            continue
        told_user = False
        delay = 0.5
        try:
            _linux_input_session(connection, xinput, X)
        except error.ConnectionClosedError as e:
            _release_held_input()
            if getattr(connection, "_overlay_ready", False):
                delay = 0.5
            print(f"[input] X connection lost ({e}); released held input, retrying in {delay:.1f}s")
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - the socket is already dead
                pass
            time.sleep(delay)
            delay = min(delay * 2, 5.0)


def raw_mouse_thread():
    if sys.platform != "win32":
        return
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HANDLE),
                    ("hCursor", wt.HANDLE), ("hbrBackground", wt.HANDLE),
                    ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR)]

    class RAWINPUTDEVICE(ctypes.Structure):
        _fields_ = [("usUsagePage", wt.USHORT), ("usUsage", wt.USHORT),
                    ("dwFlags", wt.DWORD), ("hwndTarget", wt.HWND)]

    class RAWINPUTHEADER(ctypes.Structure):
        _fields_ = [("dwType", wt.DWORD), ("dwSize", wt.DWORD),
                    ("hDevice", wt.HANDLE), ("wParam", wt.WPARAM)]

    class RAWMOUSE(ctypes.Structure):
        _fields_ = [("usFlags", wt.USHORT), ("ulButtons", wt.ULONG), ("ulRawButtons", wt.ULONG),
                    ("lLastX", wt.LONG), ("lLastY", wt.LONG), ("ulExtraInformation", wt.ULONG)]

    class RAWINPUT(ctypes.Structure):
        _fields_ = [("header", RAWINPUTHEADER), ("mouse", RAWMOUSE)]

    user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.GetRawInputData.argtypes = [ctypes.c_void_p, wt.UINT, ctypes.c_void_p,
                                       ctypes.POINTER(wt.UINT), wt.UINT]
    user32.GetRawInputData.restype = wt.UINT
    user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE), wt.UINT, wt.UINT]
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND,
                                       wt.HANDLE, wt.HINSTANCE, ctypes.c_void_p]
    user32.CreateWindowExW.restype = wt.HWND
    kernel32.GetModuleHandleW.restype = wt.HINSTANCE

    WM_INPUT, RID_INPUT, RIM_TYPEMOUSE = 0x00FF, 0x10000003, 0
    MOUSE_MOVE_ABSOLUTE = 0x01

    def wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_INPUT:
            raw = RAWINPUT()
            size = wt.UINT(ctypes.sizeof(raw))
            got = user32.GetRawInputData(lparam, RID_INPUT, ctypes.byref(raw), ctypes.byref(size),
                                         ctypes.sizeof(RAWINPUTHEADER))
            if got != 0xFFFFFFFF and raw.header.dwType == RIM_TYPEMOUSE \
                    and not raw.mouse.usFlags & MOUSE_MOVE_ABSOLUTE:
                if raw.mouse.lLastX or raw.mouse.lLastY:
                    hub.add_motion(raw.mouse.lLastX, raw.mouse.lLastY)
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc = WNDPROC(wndproc)  # keep a reference so it isn't garbage collected
    hinst = kernel32.GetModuleHandleW(None)
    wc = WNDCLASSW()
    wc.lpfnWndProc = proc
    wc.hInstance = hinst
    wc.lpszClassName = "InputOverlayRawInput"
    user32.RegisterClassW(ctypes.byref(wc))
    hwnd = user32.CreateWindowExW(0, wc.lpszClassName, "", 0, 0, 0, 0, 0, wt.HWND(-3), None, hinst, None)  # HWND_MESSAGE
    if not hwnd:
        print("[raw-mouse] could not create message window; mouse movement disabled")
        return

    rid = RAWINPUTDEVICE(0x01, 0x02, 0x100, hwnd)  # generic desktop / mouse, INPUTSINK
    if not user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(rid)):
        print("[raw-mouse] RegisterRawInputDevices failed; mouse movement disabled")
        return

    msg = wt.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


# --------------------------------------------------------------------------
# Controller input. Backends, both reduced to the same state dict (buttons
# use the XInput bitmask so the overlay only needs one format):
#   * SDL3 - sees the Steam Controller directly, even when Steam is not
#     exposing a virtual Xbox pad. Needs lib/SDL3.dll (official SDL release).
#   * GC adapter - reads the official Nintendo GameCube adapter through libusb (gcadapter.py), which SDL can't open here.
#   * Switch 2 Pro - reads that controller over USB (switch2.py), which SDL can't.
#   * XInput - fallback for Xbox pads and Steam's virtual pad.
#   A backend that has no pad right now returns None, so the next one gets a turn.
# --------------------------------------------------------------------------
MAX_PADS = 4                                       # controllers shown at once (the preset's "pads" setting goes up to this)


class _XGAMEPAD(ctypes.Structure):
    _fields_ = [("wButtons", wt.WORD), ("bLeftTrigger", ctypes.c_ubyte), ("bRightTrigger", ctypes.c_ubyte),
                ("sThumbLX", ctypes.c_short), ("sThumbLY", ctypes.c_short),
                ("sThumbRX", ctypes.c_short), ("sThumbRY", ctypes.c_short)]


class _XSTATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", wt.DWORD), ("Gamepad", _XGAMEPAD)]


class SdlBackend:
    name = "SDL3"
    INIT_GAMEPAD, INIT_EVENTS = 0x2000, 0x4000
    SENSOR_GYRO = 2
    # SDL_GamepadButton -> XInput bitmask
    BUTTONS = {0: 0x1000, 1: 0x2000, 2: 0x4000, 3: 0x8000, 4: 0x20, 5: 0x400, 6: 0x10, 7: 0x40, 8: 0x80,
               9: 0x100, 10: 0x200, 11: 0x1, 12: 0x2, 13: 0x4, 14: 0x8}

    def __init__(self, index):
        self.sdl = sdl = _load_sdl()
        sdl.SDL_SetHint.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
        sdl.SDL_Init.argtypes = [ctypes.c_uint32]
        sdl.SDL_GetGamepads.argtypes = [ctypes.POINTER(ctypes.c_int)]
        sdl.SDL_GetGamepads.restype = ctypes.POINTER(ctypes.c_uint32)
        sdl.SDL_free.argtypes = [ctypes.c_void_p]
        sdl.SDL_OpenGamepad.argtypes = [ctypes.c_uint32]
        sdl.SDL_OpenGamepad.restype = ctypes.c_void_p
        sdl.SDL_CloseGamepad.argtypes = [ctypes.c_void_p]
        sdl.SDL_GamepadConnected.argtypes = [ctypes.c_void_p]
        sdl.SDL_GamepadConnected.restype = ctypes.c_bool
        sdl.SDL_GetGamepadButton.argtypes = [ctypes.c_void_p, ctypes.c_int]
        sdl.SDL_GetGamepadButton.restype = ctypes.c_bool
        sdl.SDL_GetGamepadAxis.argtypes = [ctypes.c_void_p, ctypes.c_int]
        sdl.SDL_GetGamepadAxis.restype = ctypes.c_int16
        sdl.SDL_GetGamepadName.argtypes = [ctypes.c_void_p]
        sdl.SDL_GetGamepadName.restype = ctypes.c_char_p
        sdl.SDL_GetGamepadType.argtypes = [ctypes.c_void_p]
        sdl.SDL_GetGamepadType.restype = ctypes.c_int
        sdl.SDL_GetError.restype = ctypes.c_char_p
        sdl.SDL_GetNumGamepadTouchpads.argtypes = [ctypes.c_void_p]
        sdl.SDL_GetGamepadJoystick.argtypes = [ctypes.c_void_p]
        sdl.SDL_GetGamepadJoystick.restype = ctypes.c_void_p
        sdl.SDL_GetNumJoystickButtons.argtypes = [ctypes.c_void_p]
        sdl.SDL_GetJoystickButton.argtypes = [ctypes.c_void_p, ctypes.c_int]
        sdl.SDL_GetJoystickButton.restype = ctypes.c_bool
        sdl.SDL_GetGamepadTouchpadFinger.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_bool),
            ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float)]
        sdl.SDL_GetGamepadTouchpadFinger.restype = ctypes.c_bool
        # Motion sensors (SDL_SensorType: 1 accelerometer, 2 gyroscope). Only the gyroscope is used (rates in rad/s).
        sdl.SDL_GamepadHasSensor.argtypes = [ctypes.c_void_p, ctypes.c_int]
        sdl.SDL_GamepadHasSensor.restype = ctypes.c_bool
        sdl.SDL_SetGamepadSensorEnabled.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_bool]
        sdl.SDL_SetGamepadSensorEnabled.restype = ctypes.c_bool
        sdl.SDL_GetGamepadSensorData.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_float), ctypes.c_int]
        sdl.SDL_GetGamepadSensorData.restype = ctypes.c_bool
        sdl.SDL_SetHint(b"SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS", b"1")
        # Otherwise SDL_Init installs its own SIGINT handler, which swallows Ctrl+C.
        sdl.SDL_SetHint(b"SDL_NO_SIGNAL_HANDLERS", b"1")
        if not sdl.SDL_Init(self.INIT_GAMEPAD | self.INIT_EVENTS):
            raise OSError("SDL_Init failed: " + sdl.SDL_GetError().decode())
        self.index = index
        self.pads = {}                            # SDL instance id -> {"pad": handle, "name", "type", "gyro", "active"}, in the order they were opened
        self.next_scan = 0.0

    def _open(self, iid):
        pad = self.sdl.SDL_OpenGamepad(iid)
        if not pad:
            return
        name = (self.sdl.SDL_GetGamepadName(pad) or b"").decode(errors="replace")
        ptype = self.sdl.SDL_GetGamepadType(pad)
        print(f"[pad] {self.name}: {name} (SDL type {ptype})")
        has = bool(self.sdl.SDL_GamepadHasSensor(pad, self.SENSOR_GYRO))
        gyro = has and bool(self.sdl.SDL_SetGamepadSensorEnabled(pad, self.SENSOR_GYRO, True))
        print(f"[pad] {self.name}: gyro " + ("on" if gyro else "available but could not be enabled" if has else "not reported by this controller"))
        self.pads[iid] = {"pad": pad, "name": name, "type": ptype, "gyro": gyro, "active": False}

    def _close(self, iid):
        self.sdl.SDL_CloseGamepad(self.pads.pop(iid)["pad"])

    def _scan(self):
        """Open controllers that have appeared and close the ones that have gone. --pad N limits it to the Nth controller."""
        n = ctypes.c_int(0)
        ids = self.sdl.SDL_GetGamepads(ctypes.byref(n))
        if not ids:
            wanted = []
        else:
            try:
                wanted = [ids[i] for i in range(n.value)]
            finally:
                self.sdl.SDL_free(ids)
        if self.index is not None:
            wanted = wanted[self.index:self.index + 1] or wanted[:1]
        for iid in [i for i in self.pads if i not in wanted]:
            self._close(iid)
        for iid in wanted:
            if iid not in self.pads:
                self._open(iid)

    def poll(self):
        self.sdl.SDL_UpdateGamepads()
        for iid in [i for i, r in self.pads.items() if not self.sdl.SDL_GamepadConnected(r["pad"])]:
            self._close(iid)
        now = time.monotonic()
        if now >= self.next_scan:
            self.next_scan = now + (1.0 if self.pads else 0.5)
            self._scan()
        recs = list(self.pads.values())
        states = [self._state(r) for r in recs]
        # A GameCube adapter in PC mode shows up as four gamepads whether or not anything is plugged in. When there is more than one,
        # only the ones that have been touched are listed (the first of them if none has been yet).
        gc = [r for r in recs if r["type"] == 11]
        if len(gc) > 1:
            keep = [(r, s) for r, s in zip(recs, states) if r["type"] != 11 or r["active"]]
            states = [s for _, s in keep] or states[:1]
        return states

    def _state(self, r):
        pad = r["pad"]
        gb, ga = self.sdl.SDL_GetGamepadButton, self.sdl.SDL_GetGamepadAxis
        b = 0
        for sdl_btn, mask in self.BUTTONS.items():
            if gb(pad, sdl_btn):
                b |= mask
        # Extra buttons (SDL 15..25: misc1, paddles, touchpad click, misc2-6) as a bitmask, bit = index - 15.
        x = 0
        for idx in range(15, 26):
            if gb(pad, idx):
                x |= 1 << (idx - 15)
        # Raw joystick buttons (before SDL's gamepad mapping) as a bitmask, bit = raw index. For debugging.
        joy = self.sdl.SDL_GetGamepadJoystick(pad)
        raw = 0
        for idx in range(min(self.sdl.SDL_GetNumJoystickButtons(joy), 32) if joy else 0):
            if self.sdl.SDL_GetJoystickButton(joy, idx):
                raw |= 1 << idx
        # Touchpads: [down, x 0..1, y 0..1 (down), pressure] for each pad (0 = left, 1 = right).
        touch = []
        for t in range(min(self.sdl.SDL_GetNumGamepadTouchpads(pad), 2)):
            down, fx, fy, fp = ctypes.c_bool(), ctypes.c_float(), ctypes.c_float(), ctypes.c_float()
            if self.sdl.SDL_GetGamepadTouchpadFinger(pad, t, 0, ctypes.byref(down), ctypes.byref(fx),
                                                     ctypes.byref(fy), ctypes.byref(fp)):
                touch.append([int(down.value), round(fx.value, 3), round(fy.value, 3), round(fp.value, 2)])
        # SDL: stick Y is positive-down, triggers are 0..32767.
        state = {"c": 1, "b": b, "x": x, "r": raw, "t": touch, "ty": r["type"], "nm": r["name"],
                 "lt": ga(pad, 4) * 255 // 32767, "rt": ga(pad, 5) * 255 // 32767,
                 "lx": ga(pad, 0), "ly": -ga(pad, 1) - (ga(pad, 1) == -32768),
                 "rx": ga(pad, 2), "ry": -ga(pad, 3) - (ga(pad, 3) == -32768)}
        if r["gyro"]:                     # angular speed in rad/s about SDL's x (pitch), y (yaw) and z (roll); rounded so a still pad sends nothing new
            g = (ctypes.c_float * 3)()
            if self.sdl.SDL_GetGamepadSensorData(pad, self.SENSOR_GYRO, g, 3):
                state["g"] = [round(g[0], 2), round(g[1], 2), round(g[2], 2)]
        if not r["active"] and (b or x or abs(state["lx"]) > 8000 or abs(state["ly"]) > 8000 or abs(state["rx"]) > 8000
                                or abs(state["ry"]) > 8000 or state["lt"] > 80 or state["rt"] > 80):
            r["active"] = True            # (only used to tell a plugged-in GameCube pad from an empty adapter port)
        return state


def _load_sdl():
    """The vendored SDL3.dll on Windows, or libSDL3 on Linux."""
    if sys.platform == "win32":
        dll = BASE / "lib" / "SDL3.dll"
        if not dll.exists():
            raise OSError(f"{dll} not found")
        return ctypes.CDLL(str(dll))
    names = [str(BASE / "lib" / "libSDL3.so"), "libSDL3.so.0", "libSDL3.so"]
    last = None
    for name in names:
        try:
            return ctypes.CDLL(name)
        except OSError as e:
            last = e
    raise OSError(f"SDL3 library not found ({last})")


# evdev button code -> XInput bit. The kernel's gamepad spec names the diamond by
# compass point (south is A / Cross, north is Y / Triangle, west is X / Square).
# PlayStation and Switch pads send those compass codes. xpad and xpadneo do not:
# physical X is BTN_X (0x133, the same number as north) and physical Y is BTN_Y
# (0x134, west). A Microsoft Bluetooth pad on hid-generic or hid-microsoft does
# the same. Whether to swap is decided from the driver, below.
# BTN_TRIGGER..BTN_BASE6 (0x120-0x12b) are a plain joystick, in button order.
_JS_BTN = {
    0x120: 0x1000, 0x121: 0x2000, 0x122: 0x4000, 0x123: 0x8000,   # trigger thumb thumb2 top -> A B X Y
    0x124: 0x0100, 0x125: 0x0200,                                 # top2 pinkie -> LB RB
    0x126: 0x0020, 0x127: 0x0010,                                 # base base2 -> back start
    0x128: 0x0040, 0x129: 0x0080, 0x12A: 0x0400,                 # base3 base4 base5 -> LS RS guide
    0x130: 0x1000, 0x131: 0x2000, 0x133: 0x8000, 0x134: 0x4000,   # south east north west
    0x136: 0x0100, 0x137: 0x0200,                                 # LB RB
    0x13A: 0x0020, 0x13B: 0x0010, 0x13C: 0x0400,               # back start guide
    0x13D: 0x0040, 0x13E: 0x0080,                                 # LS RS
    0x220: 0x0001, 0x221: 0x0002, 0x222: 0x0004, 0x223: 0x0008, # d-pad up down left right
}
# BTN_BASE6 has no XInput face bit left. It is SDL's misc button (the `x` field).
_JS_EXTRA = {0x12B: 0x0001}
_JS_TRIG = {0x138: "lt", 0x139: "rt"}                            # digital triggers
# ABS_X Y Z RX RY RZ, hat X, hat Y. Used only if the device has no axis map.
_JS_FALLBACK_AXES = (0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x10, 0x11)
_JS_FALLBACK_BTNS = (0x130, 0x131, 0x133, 0x134, 0x136, 0x137, 0x138, 0x139, 0x13A, 0x13B, 0x13C, 0x13D, 0x13E)
# JSIOCGAXMAP is __u8[64], JSIOCGBTNMAP is __u16[512], JSIOCGNAME(128) is the
# identifier string. Numbers from linux/joystick.h (_IOC_READ, 'j', ...).
_JSIOCGAXMAP = 0x80406A32
_JSIOCGBTNMAP = 0x84006A34
_JSIOCGNAME = 0x80806A13


def _js_trigger(value):
    """joydev trigger axis (-32767..32767 or 0..32767) to the overlay's 0..255."""
    if value < 0:
        value += 32768
    return max(0, min(255, int(value) * 255 // 32767))


# joydev and evdev sit on top of the real driver. The hardware driver is further
# up the sysfs `device` links: xpad for the wired driver, xpadneo for Bluetooth.
_JS_SKIP_DRIVERS = {"joydev", "evdev"}
# These two report Xbox X as BTN_X and Xbox Y as BTN_Y. xpadneo's usage map
# sends 0x90003 to BTN_X and 0x90004 to BTN_Y, and SDL maps both as x:b2 y:b3.
_JS_SWAP_DRIVERS = {"xpad", "xpadneo"}
# hid-microsoft registers its sysfs driver as "microsoft". The module name is
# accepted as well. hid-generic is the fallback when neither driver claims the pad.
_JS_MS_DRIVERS = {"hid-generic", "hid-microsoft", "microsoft"}
_JS_MS_VENDOR = 0x045E


def _js_swaps_xy(driver, vendor=None):
    """True when physical X is BTN_X and physical Y is BTN_Y.

    xpad and xpadneo both do that, whatever the product string is. A Microsoft
    Bluetooth pad (USB vendor 045e) on hid-generic or hid-microsoft does too.
    PlayStation, Switch and generic joysticks follow the compass names, so
    BTN_X stays north (Y) and BTN_Y stays west (X).
    """
    name = driver or ""
    if name in _JS_SWAP_DRIVERS:
        return True
    if name in _JS_MS_DRIVERS and vendor == _JS_MS_VENDOR:
        return True
    return False


def _js_read_vendor(node):
    """Vendor id on this sysfs node, or None.

    Input devices publish it as `id/vendor` (four hex digits). USB devices
    publish `idVendor` in the same form.
    """
    for rel in ("id/vendor", "idVendor"):
        path = node / rel
        try:
            if not path.is_file():
                continue
            text = path.read_text(encoding="ascii", errors="replace")[:32].strip()
        except OSError:
            continue
        if text.lower().startswith("0x"):
            text = text[2:]
        try:
            return int(text, 16)
        except ValueError:
            continue
    return None


def _js_identity(js_path, sysfs_root=None):
    """(driver, vendor) behind a /dev/input/js* node.

    `sysfs_root` defaults to /sys/class/input. Tests pass a stand-in tree.
    vendor is an int, or None when the tree has no id file. The driver is ''
    when no hardware driver is linked.
    """
    root = Path(sysfs_root) if sysfs_root is not None else Path("/sys/class/input")
    current = root / Path(js_path).name
    seen = set()
    vendor = None
    for _ in range(8):
        try:
            resolved = current.resolve()
        except OSError:
            break
        if resolved in seen:
            break
        seen.add(resolved)
        if vendor is None:
            vendor = _js_read_vendor(current)
        link = current / "driver"
        if link.is_symlink():
            try:
                name = Path(os.readlink(link)).name
            except OSError:
                name = ""
            if name and name not in _JS_SKIP_DRIVERS:
                return name, vendor
        parent = current / "device"
        if not parent.exists():
            break
        current = parent
    return "", vendor


def _js_driver(js_path, sysfs_root=None):
    """Kernel driver behind a /dev/input/js* node, or '' if it cannot be seen.

    `sysfs_root` defaults to /sys/class/input. Tests pass a stand-in tree.
    """
    return _js_identity(js_path, sysfs_root)[0]


def _js_device_name(fd):
    """Identifier from JSIOCGNAME, or '' when the ioctl is missing."""
    import fcntl
    buf = bytearray(128)
    try:
        fcntl.ioctl(fd, _JSIOCGNAME, buf)
    except OSError:
        return ""
    return buf.split(b"\x00", 1)[0].decode("utf-8", "replace")


def _js_apply_button(state, code, down, swap_xy=False):
    """Apply one evdev button code to the overlay state. Unknown codes are ignored."""
    if not code:
        return
    if swap_xy and code == 0x133:
        code = 0x134
    elif swap_xy and code == 0x134:
        code = 0x133
    trigger = _JS_TRIG.get(code)
    if trigger:
        state[trigger] = 255 if down else 0
        return
    extra = _JS_EXTRA.get(code)
    if extra:
        field = state.get("x", 0)
        state["x"] = (field | extra) if down else (field & ~extra)
        return
    mask = _JS_BTN.get(code)
    if not mask:
        return
    if down:
        state["b"] |= mask
    else:
        state["b"] &= ~mask


def _js_apply_event(state, axes, buttons, swap_xy, data):
    """One joydev event (`<IhBB` time, value, kind, number) applied to `state`."""
    if len(data) < 8:
        raise OSError("short joystick event")
    _time, value, kind, number = struct.unpack("<IhBB", data)
    kind &= ~0x80                                              # drop the init flag
    if kind == 1 and number < len(buttons):
        _js_apply_button(state, buttons[number], bool(value), swap_xy)
    elif kind == 2 and number < len(axes):
        _js_apply_axis(state, axes[number], value)


def _js_apply_axis(state, code, value):
    """Apply one ABS_* code. Stick Y is negated so up is positive, matching XInput."""
    if code == 0x00:
        state["lx"] = value
    elif code == 0x01:
        state["ly"] = -value - (value == -32768)
    elif code == 0x02:
        state["lt"] = _js_trigger(value)
    elif code == 0x03:
        state["rx"] = value
    elif code == 0x04:
        state["ry"] = -value - (value == -32768)
    elif code == 0x05:
        state["rt"] = _js_trigger(value)
    elif code in (0x10, 0x11):
        bit_lo, bit_hi = (0x4, 0x8) if code == 0x10 else (0x1, 0x2)   # left/right or up/down
        state["b"] &= ~(bit_lo | bit_hi)
        if value < 0:
            state["b"] |= bit_lo
        elif value > 0:
            state["b"] |= bit_hi


def _js_device_maps(fd):
    """(axis ABS codes, button evdev codes) from JSIOCGAXMAP / JSIOCGBTNMAP.

    The index in each list is the number joydev puts in an event. Falls back to
    the kernel's usual order if the ioctls are missing, and says so.
    """
    import fcntl
    try:
        axes = bytearray(64)
        buttons = bytearray(1024)
        fcntl.ioctl(fd, _JSIOCGAXMAP, axes)
        fcntl.ioctl(fd, _JSIOCGBTNMAP, buttons)
    except OSError as e:
        print(f"[pad] joystick map unavailable ({e}); using the standard button order")
        return list(_JS_FALLBACK_AXES), list(_JS_FALLBACK_BTNS)
    return list(axes), list(struct.unpack("<512H", buttons))


class LinuxJsBackend:
    """Gamepads that show up as /dev/input/js* (the kernel joydev interface).

    Like XInput on Windows this is the fallback: SDL3 sees the same pads with better mappings and gyro, so these are only used when SDL
    finds none (libSDL3 missing, say). Pads are picked up and dropped as they are plugged in and out."""

    name = "Linux joystick"
    fallback = True

    def __init__(self, index):
        if sys.platform == "win32":
            raise OSError("Linux joystick is not used on Windows")
        self.root = Path("/dev/input")
        if not self.root.is_dir():
            raise OSError("no /dev/input")
        self.index = index
        self.devs = {}                            # path -> {"fd", "axes", "buttons", "swap_xy", "state"}
        self.failed = set()                       # paths that could not be opened (permissions); retried when the device list changes
        self.next_scan = 0.0
        self.seen = ()

    def _paths(self):
        paths = sorted((p for p in self.root.glob("js*") if p.name[2:].isdigit()), key=lambda p: int(p.name[2:]))
        if self.index is not None:
            paths = paths[self.index:self.index + 1]
        return paths

    def _open(self, path):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        except OSError as e:
            if path not in self.failed:
                print(f"[pad] cannot read {path}: {e}")
                self.failed.add(path)
            return
        axes, buttons = _js_device_maps(fd)
        pad_name = _js_device_name(fd) or path.name
        driver, vendor = _js_identity(path)
        self.devs[path] = {"fd": fd, "axes": axes, "buttons": buttons, "swap_xy": _js_swaps_xy(driver, vendor), "path": path,
                           "state": {"c": 1, "b": 0, "x": 0, "r": 0, "t": [], "ty": 0, "nm": pad_name,
                                     "lt": 0, "rt": 0, "lx": 0, "ly": 0, "rx": 0, "ry": 0}}
        label = f"{pad_name} [{driver}]" if driver else pad_name
        print(f"[pad] {self.name}: {label}")

    def _close(self, path):
        dev = self.devs.pop(path)
        with contextlib.suppress(OSError):
            os.close(dev["fd"])

    def poll(self):
        now = time.monotonic()
        if now >= self.next_scan:
            self.next_scan = now + 1.0
            paths = self._paths()
            if tuple(paths) != self.seen:
                self.seen = tuple(paths)
                self.failed &= set(paths)
            for path in list(self.devs):
                if path not in paths:
                    self._close(path)
            for path in paths:
                if path not in self.devs and path not in self.failed:
                    self._open(path)
        states = []
        for path, dev in sorted(self.devs.items(), key=lambda kv: int(kv[0].name[2:])):
            gone = False
            while True:
                try:
                    data = os.read(dev["fd"], 8)
                except BlockingIOError:
                    break
                except OSError:                   # ENODEV once the pad is unplugged
                    gone = True
                    break
                if len(data) < 8:
                    gone = True
                    break
                _js_apply_event(dev["state"], dev["axes"], dev["buttons"], dev["swap_xy"], data)
            if gone:
                self._close(path)
                continue
            states.append(dict(dev["state"]))
        return states


class XInputBackend:
    name = "XInput"
    fallback = True                              # only used when no other backend has found a controller (SDL sees Xbox pads too)

    def __init__(self, slot):
        if sys.platform != "win32":
            raise OSError("XInput is Windows-only")
        for name in ("xinput1_4", "xinput1_3", "xinput9_1_0"):
            try:
                self.dll = ctypes.WinDLL(name)
                break
            except OSError:
                continue
        else:
            raise OSError("XInput not available")
        self.slot, self.active = slot, ()

    def poll(self):
        states, active = [], []
        for i in ([self.slot] if self.slot is not None else range(4)):
            st = _XSTATE()
            if self.dll.XInputGetState(i, ctypes.byref(st)) == 0:
                g = st.Gamepad
                active.append(i)
                states.append({"c": 1, "b": g.wButtons, "lt": g.bLeftTrigger, "rt": g.bRightTrigger,
                               "lx": g.sThumbLX, "ly": g.sThumbLY, "rx": g.sThumbRX, "ry": g.sThumbRY})
        if tuple(active) != self.active:
            self.active = tuple(active)
            print(f"[pad] XInput slots {list(active)}" if active else "[pad] XInput: none")
        return states


class BackendRunner(threading.Thread):
    """Polls ONE controller backend on its own thread and keeps its latest controllers in `states`.

    Looking for a device that isn't there can be slow (the GameCube adapter reader scans every USB device, about 0.3 s, every couple of seconds
    while no adapter is plugged in). On the shared loop that froze every controller on screen for that long, over and over, so each backend
    gets a thread of its own and a slow one can only hold up itself.

    A backend that throws is skipped for a while (1 s, doubling up to 30 s, back to normal after one good poll) and contributes nothing meanwhile.
    Its error message is throttled: the first one is printed, then at most one per minute with a repeat count."""

    def __init__(self, backend):
        super().__init__(daemon=True, name="pad-" + backend.name)
        self.backend = backend
        self.states = []                  # replaced (never edited) by this thread; the merging loop only reads it
        self.retry_at = 0.0
        self.delay = 0.0
        self.last_print = -60.0
        self.repeats = 0

    def run(self):
        b = self.backend
        while True:
            now = time.monotonic()
            if now >= self.retry_at:
                try:
                    res = b.poll()
                    self.delay = 0.0                 # one good poll resets the back-off
                    self.states = [res] if isinstance(res, dict) else list(res or [])
                except Exception as e:  # noqa: BLE001 - one misbehaving backend must not stop the others
                    self.states = []
                    self.delay = min(30.0, (self.delay or 0.5) * 2)
                    self.retry_at = now + self.delay
                    if now - self.last_print >= 60:
                        extra = f" (repeated {self.repeats} times)" if self.repeats else ""
                        print(f"[pad] {b.name} error: {e!r}{extra}")
                        self.last_print, self.repeats = now, 0
                    else:
                        self.repeats += 1
            time.sleep(1 / 120 if self.states else 0.25)


def gamepad_thread(index):
    runners = []
    classes = [SdlBackend, GcAdapterBackend, Switch2ProBackend]
    classes.append(XInputBackend if sys.platform == "win32" else LinuxJsBackend)
    for cls in classes:
        try:
            runners.append(BackendRunner(cls(index)))
        except OSError as e:
            print(f"[pad] {cls.name} unavailable: {e}")
    if not runners:
        print("[pad] no controller backend available; controller disabled")
        return
    for r in runners:
        r.start()
    last = None
    while True:
        states = []
        for r in runners:                           # every backend adds the controllers it sees (the fallback only if there are none yet)
            if getattr(r.backend, "fallback", False) and states:
                continue
            states.extend(r.states)
        states = states[:MAX_PADS]
        if states != last:
            if len(states) != len(last or []):
                print(f"[pad] {len(states)} controller(s) connected" if states else "[pad] controller disconnected")
            last = states
            hub.pad_state = states
            hub.emit({"p": states})
        time.sleep(1 / 240 if states else 0.25)


# --------------------------------------------------------------------------
# Web server
# --------------------------------------------------------------------------
LOOPBACK = {"127.0.0.1", "localhost", "[::1]", "::1"}
LOOPBACK_ONLY = web.AppKey("loopback_only", bool)          # keys of the web application's shared state
CONFIG = web.AppKey("config", config.Config)
THEMES = web.AppKey("themes", themes.Themes)
BOUND_PORT = web.AppKey("bound_port", int)                 # the port the listening socket actually got
INSTANCE_TOKEN = web.AppKey("instance_token", str)         # ties /api/id to the redirect file this process wrote
APP_ID = "input-overlay"                                   # what /api/id returns, so a stranger on the port is not "us"


# --------------------------------------------------------------------------
# LAN access (a second PC loading the overlay, as in two-PC streaming)
#
# By default the server answers this PC only. It will listen on a network address only when told to with --allow-lan, which takes the address(es)
# that may connect. Then, for anything that is not this PC:
#   1. the connecting address must be one of the allowed ones (a neighbour on the same network, or in the same building, is refused),
#   2. the request must carry a long random secret (a link with ?token=..., which sets a cookie), compared in constant time,
#   3. an address that sends the wrong secret too many times is shut out for a while.
# Allowed addresses can't be a whole big network (0.0.0.0/0 and the like are refused). None of this encrypts the traffic: see the README for how to
# make sure nobody on a shared network can capture it (a direct cable, a VPN such as Tailscale, or --tls-cert / --tls-key).
# --------------------------------------------------------------------------
LAN = {"networks": [], "token": None, "host": None, "port": None, "ssl": None}
TOKEN_FILE = config.APP_DIR / "lan-token.txt"
MIN_PREFIX = {4: 24, 6: 64}                          # the widest network that may be allowed: a /24 (IPv4, 256 addresses) or a /64 (IPv6)
FAIL_LIMIT, FAIL_WINDOW, FAIL_BLOCK = 10, 60.0, 300.0         # this many wrong secrets within 60 s shuts an address out for 5 minutes
_failures, _blocked = {}, {}


# The port OBS and Stream Deck are told about when the user has not chosen one.
# Everywhere after startup uses the port the socket actually bound, so this number stays in one place.
DEFAULT_PORT = 8765


class _PortAction(argparse.Action):
    """Remember that --port was typed. The default must not count: only an explicit port is a promise to stay on it."""

    def __call__(self, parser, namespace, values, option_string=None):
        namespace.port = values
        namespace.port_explicit = True


def add_network_args(ap):
    """The options every way of starting the server shares."""
    ap.set_defaults(port_explicit=False)
    ap.add_argument("--host", default="127.0.0.1", help="address to listen on (default: this PC only)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, action=_PortAction,
                    help="port to listen on (default: %(default)s). If you pass this and the port is taken, the program stops instead of choosing another.")
    ap.add_argument("--pad", type=int, default=None, help="controller index when several are connected (default: first)")
    ap.add_argument("--allow-lan", nargs="+", metavar="ADDRESS", default=None,
                    help="needed to listen on anything but this PC: the address(es) or network(s) allowed to connect, e.g. 192.168.1.50")
    ap.add_argument("--tls-cert", help="certificate file, to serve https/wss (with --tls-key)")
    ap.add_argument("--tls-key", help="private key file for --tls-cert")


def parse_allow_lan(values):
    """The networks named by --allow-lan (addresses or CIDR networks, spaces or commas between them). ValueError says what is wrong."""
    nets = []
    for value in values or []:
        for part in str(value).split(","):
            part = part.strip()
            if not part:
                continue
            try:
                net = ipaddress.ip_network(part, strict=False)
            except ValueError:
                raise ValueError(f"--allow-lan: {part!r} is not an address or a network (an example: 192.168.1.50)") from None
            if net.prefixlen < MIN_PREFIX[net.version]:
                raise ValueError(f"--allow-lan: {part!r} is far too wide: it would let a whole network in. Name the one PC that needs access, "
                                 f"or at most a /{MIN_PREFIX[net.version]} network.")
            nets.append(net)
    return nets


def load_token():
    """The secret other PCs must present: created once, kept in the settings folder, and the same from then on. Delete the file for a new one."""
    try:
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if len(token) >= 20:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    return token


def lan_setup(args):
    """Check the network options and switch LAN access on or off. Returns a message that says what is wrong, or None when all is well."""
    LAN.update(networks=[], token=None, host=args.host, port=args.port, ssl=None)
    cert, key = getattr(args, "tls_cert", None), getattr(args, "tls_key", None)
    if bool(cert) != bool(key):
        return "--tls-cert and --tls-key have to be given together."
    if cert:
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cert, key)
        except (OSError, ssl.SSLError) as e:
            return f"Could not load the certificate: {e}"
        LAN["ssl"] = ctx
    allow = getattr(args, "allow_lan", None)
    if args.host in LOOPBACK:
        return "--allow-lan only makes sense together with --host set to this PC's network address (it is %s now)." % args.host if allow else None
    if not allow:
        return (f"Input Overlay won't listen on {args.host}: that would let other devices on the network read every key you type.\n\n"
                "To let ONE other PC load the overlay (two-PC streaming), start it with --allow-lan and that PC's address, for example:\n"
                "    InputOverlay.exe --host 0.0.0.0 --allow-lan 192.168.1.50\n\n"
                "Only that address is let in, and it also needs the secret link shown in Settings.")
    try:
        LAN["networks"] = parse_allow_lan(allow)
    except ValueError as e:
        return str(e)
    if not LAN["networks"]:
        return "--allow-lan needs at least one address."
    LAN["token"] = load_token()
    return None


def remote_ip(request):
    """The address a request came from (an IPv4 address that arrived as ::ffff:a.b.c.d counts as the IPv4 address), or None if there isn't one."""
    try:
        ip = ipaddress.ip_address((request.remote or "").split("%")[0])
    except ValueError:
        return None
    return ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped else ip


def lan_verdict(ip, supplied, now=None):
    """None when a request may go on, otherwise why it is refused. This PC is always let in; anything else needs LAN access switched on, an
    allowed address and the secret."""
    now = time.monotonic() if now is None else now
    if ip is not None and ip.is_loopback:
        return None
    if not LAN["networks"]:
        return "this program only answers on this PC"
    if ip is None or not any(ip in net for net in LAN["networks"]):
        return "address not allowed"
    if _blocked.get(ip, 0) > now:
        return "too many wrong secrets: try again later"
    if supplied and hmac.compare_digest(supplied.encode(), LAN["token"].encode()):
        _failures.pop(ip, None)
        return None
    recent = [t for t in _failures.get(ip, []) if now - t < FAIL_WINDOW] + [now]
    _failures[ip] = recent
    if len(recent) >= FAIL_LIMIT:
        _blocked[ip] = now + FAIL_BLOCK
        _failures.pop(ip, None)
    return "wrong or missing secret"


def supplied_token(request):
    return request.cookies.get("io_token") or request.query.get("token") or request.headers.get("X-IO-Token") or ""


def local_addresses(host):
    """The addresses other PCs can use to reach this one: the one it listens on, or (when it listens on all of them) this PC's own."""
    if host not in ("0.0.0.0", "::", ""):
        return [host]
    found = []
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            a = info[4][0]
            if a not in found and not a.startswith(("127.", "169.254.")):
                found.append(a)
    return found


async def api_id(request):
    """Who is answering, on which port, and the OBS file that points here.

    A second launch reads the redirect file and checks this. The token is the one written into that file, so a
    different program (or another Windows user) that happens to be on the same port does not match.
    """
    try:
        port = request.app[BOUND_PORT]
        token = request.app[INSTANCE_TOKEN]
    except KeyError:
        raise web.HTTPServiceUnavailable(text="not ready") from None
    return web.json_response({"app": APP_ID, "port": port, "token": token, "obsFile": obs_file_url()})


async def api_lan(request):
    """How another PC reaches this one, with the secret. Only ever answered to this PC itself, never to the network."""
    ip = remote_ip(request)
    if ip is None or not ip.is_loopback:
        raise web.HTTPForbidden(text="only answered to this PC")
    if not LAN["networks"]:
        return web.json_response({"enabled": False})
    scheme = "https" if LAN["ssl"] else "http"
    return web.json_response({"enabled": True, "tls": bool(LAN["ssl"]), "allowed": [str(n) for n in LAN["networks"]], "port": LAN["port"],
                              "urls": [f"{scheme}://{h}:{LAN['port']}/?token={LAN['token']}" for h in local_addresses(LAN["host"])]})


def split_host_header(value):
    """(hostname, port or None) from a Host header. An IPv6 name keeps its brackets, so '[::1]' stays one piece."""
    value = value or ""
    if value.startswith("["):
        name, sep, rest = value.partition("]")
        if not sep:
            return value, None
        name = name + "]"
        if rest.startswith(":") and rest[1:].isdigit():
            return name, int(rest[1:])
        return name, None
    if value.count(":") == 1:
        name, port = value.rsplit(":", 1)
        if port.isdigit():
            return name, int(port)
    return value, None


def bound_port_of(request):
    """The port this process bound, or None when the caller has no listening socket (unit tests of the guard)."""
    app = getattr(request, "app", None)
    if app is None:
        return None
    try:
        port = app[BOUND_PORT]
    except KeyError:
        return None
    return port if isinstance(port, int) and port > 0 else None


def opaque_document_navigation(request):
    """The one request a local redirect file is allowed to make with an opaque origin.

    OBS loads obs-overlay.html from disk, and that file navigates here. Current Chrome sends that top-level GET
    with no Origin header at all (Sec-Fetch-Site: cross-site, Sec-Fetch-Mode: navigate, Sec-Fetch-Dest: document),
    which this guard already allows. A browser that instead sends Origin: null for the file:// origin is the same
    navigation. Only the overlay page itself is let through. /api/ and the WebSocket stay refused, so some other
    site still cannot read keystrokes or switch presets.
    """
    if request.method not in ("GET", "HEAD"):
        return False
    if request.path not in ("/", "/index.html", "/settings", "/settings.html"):
        return False
    mode = request.headers.get("Sec-Fetch-Mode", "")
    dest = request.headers.get("Sec-Fetch-Dest", "")
    return mode in ("", "navigate") and dest in ("", "document")


@web.middleware
async def guard(request, handler):
    """Stop other websites from reading the keystroke stream or editing presets.

    A page on any origin can open ws://127.0.0.1:<port>, so reject cross-origin requests (Origin must match Host)
    and, when bound to loopback, requests whose Host isn't loopback (DNS rebinding). Once we know the port we
    actually bound, a Host header for any other port is refused too.
    """
    why = lan_verdict(remote_ip(request), supplied_token(request))
    if why:
        raise web.HTTPForbidden(text=why)
    host_header = request.headers.get("Host", "")
    origin = request.headers.get("Origin")
    if origin and urlparse(origin).netloc != host_header:
        # Origin: null is the opaque file:// origin, and only on the top-level page load described above.
        if not (origin == "null" and opaque_document_navigation(request)):
            raise web.HTTPForbidden(text="cross-origin request refused")
    if request.app[LOOPBACK_ONLY] and host_header.rsplit(":", 1)[0] not in LOOPBACK:
        raise web.HTTPForbidden(text="unexpected Host header")
    bound = bound_port_of(request)
    if bound is not None:
        _name, port = split_host_header(host_header)
        if port is None:
            port = 443 if request.secure else 80
        if port != bound:
            raise web.HTTPForbidden(text="unexpected Host header")
    # Switching presets is a plain GET, so a web page could trigger it with an <img>. Browsers label such requests;
    # Stream Deck / curl / OBS don't send this header at all, so they are unaffected.
    # "same-site" (another program on localhost:<other port>) is refused too: only this page itself may call the API.
    if request.path.startswith("/api/") and request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
        raise web.HTTPForbidden(text="cross-site request refused")
    return await handler(request)


@web.middleware
async def security_headers(request, handler):
    """Every response says "don't guess the file type" (the pages and theme files add their own, stricter headers on top)."""
    try:
        resp = await handler(request)
    except web.HTTPException as e:
        e.headers.setdefault("X-Content-Type-Options", "nosniff")
        raise
    if not resp.prepared:
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        ip = remote_ip(request)
        if LAN["token"] and request.query.get("token") and ip is not None and not ip.is_loopback:
            # the guard already checked the secret: remember it, so the page's own requests and its WebSocket carry it without the link
            resp.set_cookie("io_token", LAN["token"], httponly=True, samesite="Strict", secure=request.secure, max_age=90 * 24 * 3600)
    return resp


CLIENT_QUEUE = 2000               # messages a client may have waiting before it counts as stalled (a few seconds of a busy controller)


async def client_sender(ws, queue):
    """Sends one client's messages, in order. It is a task of its own, so a client that stops reading (a frozen OBS source, a suspended tab) only
    holds up itself: after 5 seconds without being able to send, it is dropped, and the overlay reconnects and picks up from the current state."""
    try:
        while True:
            await asyncio.wait_for(ws.send_str(await queue.get()), 5)
    except Exception:  # noqa: BLE001 - closed, reset or too slow: drop this client
        pass
    finally:
        hub.clients.pop(ws, None)
        with contextlib.suppress(Exception):
            await ws.close()


async def ws_handler(request):
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)
    await ws.send_str(json.dumps({"v": BUILD_ID}))
    queue = asyncio.Queue(maxsize=CLIENT_QUEUE)
    hub.clients[ws] = queue
    sender = asyncio.create_task(client_sender(ws, queue))
    if hub.pad_state is not None:
        queue.put_nowait(json.dumps({"p": hub.pad_state}, separators=(",", ":")))
    try:
        async for m in ws:
            if m.type == WSMsgType.ERROR:
                break
    finally:
        hub.clients.pop(ws, None)
        sender.cancel()
    return ws


# Themes are CSS + assets that people share, so the overlay pages refuse to load anything from outside this server
# (a theme can't phone home with @import / url(https://...)) and can't run script: only this page's own scripts carry the
# per-request nonce, so script smuggled in through a theme's artwork has no nonce and is blocked.
HOST_RE = re.compile(r"^[A-Za-z0-9.\-]+(:\d{1,5})?$|^\[[0-9A-Fa-f:]+\](:\d{1,5})?$")


def host_for_csp(request):
    """The host connect-src may open a WebSocket to.

    A Host header that matches HOST_RE is echoed (so localhost and [::1] work). When we know the bound port, that
    port replaces whatever the header claimed, so a spoofed Host cannot widen connect-src onto a different port.
    """
    raw = request.host if HOST_RE.match(request.host or "") else "127.0.0.1"
    bound = bound_port_of(request)
    if not bound:
        return raw
    name, _port = split_host_header(raw)
    if not name or not re.fullmatch(r"[A-Za-z0-9.\-]+|\[[0-9A-Fa-f:]+\]", name):
        name = "127.0.0.1"
    return f"{name}:{bound}"


def page_csp(request, nonce):
    host = host_for_csp(request)
    ws = "wss" if request.secure else "ws"
    return (f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            f"font-src 'self' data:; connect-src 'self' {ws}://{host}; frame-src 'self'; frame-ancestors 'self'; object-src 'none'; "
            "base-uri 'self'; form-action 'self'")


# Files from a theme folder are only ever sub-resources; if someone opens one directly, nothing in it may run.
THEME_FILE_CSP = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:"


def static_page(name):
    async def handler(request):
        nonce = secrets.token_urlsafe(16)
        html = (ROOT / name).read_text(encoding="utf-8").replace("<script>", f'<script nonce="{nonce}">')
        return web.Response(text=html, content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store", "Content-Security-Policy": page_csp(request, nonce),
                                     "X-Content-Type-Options": "nosniff"})
    return handler


CONTENT_TYPES = {".css": "text/css", ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png", ".gif": "image/gif",
                 ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".ttf": "font/ttf", ".otf": "font/otf",
                 ".woff": "font/woff", ".woff2": "font/woff2"}


async def theme_file(request):
    p = request.app[THEMES].resolve(request.match_info["id"], request.match_info["path"])
    if p is None:
        raise web.HTTPNotFound()
    resp = web.FileResponse(p, headers={"Cache-Control": "no-cache", "Content-Security-Policy": THEME_FILE_CSP,
                                        "X-Content-Type-Options": "nosniff"})
    resp.content_type = CONTENT_TYPES.get(p.suffix.lower(), "application/octet-stream")
    return resp


async def api_themes(request):
    t = request.app[THEMES]
    return web.json_response({"themes": t.list(), "dir": str(t.user)})


def open_folder(folder):
    """Open a directory in the file manager (Explorer on Windows, xdg-open elsewhere)."""
    if hasattr(os, "startfile"):
        os.startfile(str(folder))
    else:
        subprocess.Popen(["xdg-open", str(folder)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def api_open_themes(request):
    folder = request.app[THEMES].ensure_user_dir()
    try:
        open_folder(folder)
    except OSError as e:
        raise web.HTTPInternalServerError(text=str(e)) from None
    return web.json_response({"ok": True, "dir": str(folder)})


# --------------------------------------------------------------------------
# Update notice. About once a day (if "Check for new versions" is on) the program asks GitHub for the latest release of this project and
# remembers its version number and page. Nothing is downloaded or installed, nothing about you is sent, and the only place it shows is the
# Settings page and the tray menu. INPUT_OVERLAY_UPDATE_API exists for testing against a local stand-in.
# --------------------------------------------------------------------------
# Windows and Linux are released separately: Windows as "v1.2.0" (GitHub's "latest" release), Linux as "linux-v1.2.0" (never marked latest),
# so the Linux program reads the list of releases and takes the newest Linux one.
TAG_PREFIX = "v" if sys.platform == "win32" else "linux-v"
UPDATE_API = os.environ.get("INPUT_OVERLAY_UPDATE_API") or (
    "https://api.github.com/repos/Ethral-T/input-overlay/releases/" + ("latest" if sys.platform == "win32" else "?per_page=30"))
RELEASES_URL = "https://github.com/Ethral-T/input-overlay/releases/"
UPDATE_EVERY = 24 * 3600
update = {"checked": 0.0, "latest": None, "url": None, "error": None}


def parse_version(text):
    m = re.fullmatch(r"v?(\d{1,4})\.(\d{1,4})(?:\.(\d{1,4}))?", text or "")
    return tuple(int(g or 0) for g in m.groups()) if m else None


def update_snapshot():
    latest = parse_version(update["latest"])
    return {"enabled": config.shared().settings["updateCheck"], "current": VERSION, "latest": update["latest"], "url": update["url"],
            "available": bool(latest and latest > parse_version(VERSION)), "checked": update["checked"], "error": update["error"]}


async def check_update():
    """Ask GitHub for the latest release. Only a version number and a link on this project's own releases page are accepted from the reply."""
    try:
        headers = {"User-Agent": f"InputOverlay/{VERSION}", "Accept": "application/vnd.github+json"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10), headers=headers) as s:
            async with s.get(UPDATE_API) as r:
                if r.status != 200:
                    raise ValueError(f"GitHub answered {r.status}")
                data = await r.json(content_type=None)
        if isinstance(data, list):                    # the list of releases, newest first: take the newest published one for this platform
            data = next((d for d in data if isinstance(d, dict) and not d.get("draft") and not d.get("prerelease")
                         and str(d.get("tag_name", "")).startswith(TAG_PREFIX)), None) or {}
        tag, url = data.get("tag_name"), data.get("html_url")
        if not isinstance(tag, str) or not tag.startswith(TAG_PREFIX) or parse_version(tag[len(TAG_PREFIX):]) is None \
                or not isinstance(url, str) or not url.startswith(RELEASES_URL):
            raise ValueError("unexpected reply")
        update.update(latest=tag[len(TAG_PREFIX):], url=url, error=None, checked=time.time())
    except Exception as e:  # noqa: BLE001 - no network, GitHub down, odd reply: just try again later
        update.update(error=str(e) or type(e).__name__, checked=time.time() - UPDATE_EVERY + 3600)         # try again in an hour
    return update_snapshot()


async def update_checker():
    await asyncio.sleep(20)                                   # let the program settle first
    while True:
        if config.shared().settings["updateCheck"] and time.time() - update["checked"] >= UPDATE_EVERY:
            await check_update()
        await asyncio.sleep(600)


async def api_update(request):
    return web.json_response(update_snapshot())


async def api_update_check(request):
    return web.json_response(await check_update())


async def api_list(request):
    cfg = request.app[CONFIG]
    return web.json_response({"active": cfg.active, "settings": cfg.settings, "presets": cfg.as_list()})


async def api_put_settings(request):
    try:
        saved = request.app[CONFIG].put_settings(await request.json())
    except (ValueError, TypeError) as e:
        raise web.HTTPBadRequest(text=str(e)) from None
    hub.emit({"reload": 1})
    return web.json_response(saved)


def set_active(ref=None, step=0):
    """Switch the active preset (by name / 1-based position, or +1/-1 to cycle) and tell the overlays."""
    cfg = config.shared()
    name = cfg.cycle(step) if step else cfg.set_active(ref)
    hub.emit({"reload": 1})
    print(f"[preset] active: {name}")
    return name


async def api_switch(request):
    ref = request.match_info.get("name") or request.query.get("preset")
    if not ref:
        return web.json_response({"active": request.app[CONFIG].active})   # /api/switch with no name = just report
    try:
        return web.json_response({"active": set_active(ref)})
    except KeyError:
        raise web.HTTPNotFound(text=f"no preset called {ref!r}") from None


def gyro_state(cfg):
    """The gyro mode the active preset shows right now: the shared (all presets) value if Gyro is shared, else the preset's own."""
    mode = cfg.settings["gyro"] if cfg.settings["scope"].get("gyro") else cfg.presets[cfg.active].get("gyro", "off")
    return mode, mode in ("tilt", "both"), mode in ("aim", "both")


def set_gyro(kind, action):
    """Turn the gyro tilt and/or aim display on, off or over (toggle) for EVERY preset: it sets the shared "all presets" gyro value (and marks
    Gyro as shared), saves it, and tells the overlays. kind: "tilt", "aim" or "all" (both); action: "on", "off" or "toggle"."""
    cfg = config.shared()
    with cfg.lock:
        _, tilt, aim = gyro_state(cfg)
        if kind == "all" and action == "toggle":          # "toggle both": off if either is showing, otherwise both on
            action = "off" if tilt or aim else "on"
        change = lambda cur: {"on": True, "off": False, "toggle": not cur}[action]
        if kind in ("tilt", "all"):
            tilt = change(tilt)
        if kind in ("aim", "all"):
            aim = change(aim)
        mode = "both" if tilt and aim else "tilt" if tilt else "aim" if aim else "off"
        cfg.put_settings({**cfg.settings, "gyro": mode, "scope": {**cfg.settings["scope"], "gyro": True}})
    hub.emit({"reload": 1})
    print(f"[gyro] all presets: {mode}")
    return {"applies_to": "all presets", "gyro": mode, "tilt": tilt, "aim": aim}


async def api_gyro(request):
    """/api/gyro (report), /api/gyro/on|off|toggle (both displays), /api/gyro/tilt[/on|off|toggle], /api/gyro/aim[/on|off|toggle]"""
    kind, action = request.match_info.get("kind"), request.match_info.get("action")
    if not kind:
        cfg = request.app[CONFIG]
        mode, tilt, aim = gyro_state(cfg)
        return web.json_response({"applies_to": "all presets" if cfg.settings["scope"].get("gyro") else "each preset on its own",
                                  "gyro": mode, "tilt": tilt, "aim": aim})
    if kind in ("on", "off", "toggle") and not action:
        kind, action = "all", kind
    if kind not in ("tilt", "aim", "all") or (action or "toggle") not in ("on", "off", "toggle"):
        raise web.HTTPNotFound(text="use /api/gyro/{on|off|toggle} or /api/gyro/{tilt|aim}/{on|off|toggle}")
    return web.json_response(set_gyro(kind, action or "toggle"))


async def api_next(request):
    return web.json_response({"active": set_active(step=1)})


async def api_prev(request):
    return web.json_response({"active": set_active(step=-1)})


async def api_put(request):
    cfg = request.app[CONFIG]
    name = request.match_info["name"]
    try:
        saved = cfg.put(name, await request.json(), rename_from=request.query.get("from"))
    except (ValueError, TypeError) as e:
        raise web.HTTPBadRequest(text=str(e)) from None
    hub.emit({"reload": 1})        # running OBS sources pick up the change
    return web.json_response(saved)


async def api_delete(request):
    try:
        request.app[CONFIG].delete(request.match_info["name"])
    except KeyError:
        raise web.HTTPNotFound() from None
    except ValueError as e:
        raise web.HTTPBadRequest(text=str(e)) from None
    hub.emit({"reload": 1})
    return web.json_response({"ok": True})


async def broadcaster():
    while True:
        msg = await hub.queue.get()
        for ws, queue in list(hub.clients.items()):
            try:
                queue.put_nowait(msg)
            except asyncio.QueueFull:               # this client has stopped reading: let it go; the others carry on
                hub.clients.pop(ws, None)
                asyncio.create_task(ws.close())


async def motion_flusher():
    while True:
        await asyncio.sleep(1 / 60)
        dx, dy = hub.take_motion()
        if dx or dy:
            hub.emit({"d": [dx, dy]})


async def stuck_key_sweeper():
    """Release keys whose key-up Windows never delivered (Win+L, a UAC prompt, focus moving to an admin game).
    Without this they stay in _down_keys forever: the overlay shows them held and the next real press is swallowed
    by the auto-repeat filter in on_press. Caveat: while a higher-integrity (admin) window has focus Windows may
    report keys as up, but that only releases keys the hook couldn't see properly anyway.

    The low-level keyboard hook runs a moment BEFORE Windows updates the state GetAsyncKeyState reads, so a key that was
    pressed just now can briefly read as "up". To never drop a key that is really held, a key is only released after it
    has read as up on two sweeps in a row (a quarter of a second apart)."""
    user32 = ctypes.WinDLL("user32")              # loaded here, not at import time, so the module still imports off Windows (tests)
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    looked_up = set()                             # keys that read as up on the previous sweep
    while True:
        await asyncio.sleep(0.25)
        up_now = set()
        for vk in list(_down_keys):                       # iterate a copy: the keyboard hook thread edits the set
            real = 13 if vk == 269 else vk                    # 269 = numpad Enter's own code, not a real VK; VK_RETURN covers both Enters
            if not user32.GetAsyncKeyState(real) & 0x8000:    # high bit set = down right now
                if vk in looked_up:                       # up on two sweeps in a row: the key-up really was missed
                    _down_keys.discard(vk)
                    hub.emit({"k": [vk, 0]})
                else:
                    up_now.add(vk)                        # maybe just the hook being ahead of Windows: check again next time
        looked_up = up_now


# --------------------------------------------------------------------------
# The port we actually got, and the local file OBS keeps as its Browser Source
# --------------------------------------------------------------------------
OBS_REDIRECT_NAME = "obs-overlay.html"
# The redirect file carries this token; /api/id returns the same one. A program that merely listens on the port cannot guess it.
_REDIRECT_URL = re.compile(r"(https?)://127\.0\.0\.1:(\d+)/")
_REDIRECT_TOKEN = re.compile(r"input-overlay-token:([0-9a-fA-F]{16,})")
_held_lock = None                              # the single-instance lock this process owns, released when the process exits
_site_runner = None                            # kept alive so the listening server is not collected


def obs_redirect_path():
    """The page OBS should load. It lives next to config.json, which is %APPDATA%\\InputOverlay on Windows."""
    return config.APP_DIR / OBS_REDIRECT_NAME


def obs_file_url():
    """file:/// URL of the redirect page, the form OBS's Browser Source accepts."""
    return obs_redirect_path().resolve().as_uri()


def obs_redirect_html(port, scheme="http", token=""):
    """A tiny page that sends the browser to the port this process bound, keeping the query string.

    location.search is "" or "?preset=…&theme=…", so a pinned Browser Source still pins after the port moves.
    The meta refresh is the fallback for a browser with JavaScript off; it cannot see the query, so it opens
    whatever preset is active. The token comment is how a second launch recognises this process.
    """
    if scheme not in ("http", "https"):
        scheme = "http"
    port = int(port)
    token = re.sub(r"[^0-9a-fA-F]", "", token)
    base = f"{scheme}://127.0.0.1:{port}/"
    return (
        "<!DOCTYPE html>\n"
        "<html lang=\"en\">\n"
        "<head>\n"
        "<meta charset=\"utf-8\">\n"
        "<title>Input Overlay</title>\n"
        f"<!-- input-overlay-token:{token} -->\n"
        "<script>\n"
        "  // OBS loads this file. The program rewrites it on every launch with the port it actually bound.\n"
        "  // location.replace drops the file from history. The query (?preset=…, ?theme=…) and the hash are copied across.\n"
        f"  location.replace(\"{base}\" + location.search + location.hash);\n"
        "</script>\n"
        f"<meta http-equiv=\"refresh\" content=\"0;url={base}\">\n"
        "</head>\n"
        "<body>\n"
        f"<p><a href=\"{base}\">Open Input Overlay</a></p>\n"
        "</body>\n"
        "</html>\n"
    )


def write_obs_redirect(port, scheme="http", token=""):
    """Write the redirect page atomically: a temp file in the same folder, then replace.

    A reader never sees a half-written page, and a crash mid-write leaves the previous page in place.
    """
    path = obs_redirect_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    html = obs_redirect_html(port, scheme, token)
    fd, tmp_name = tempfile.mkstemp(prefix=".obs-overlay-", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(html)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return path


def parse_obs_redirect(text):
    """scheme, port and token from a redirect page, or None if it is not one of ours."""
    if not text:
        return None
    url = _REDIRECT_URL.search(text)
    token = _REDIRECT_TOKEN.search(text)
    if not url or not token:
        return None
    return {"scheme": url.group(1), "port": int(url.group(2)), "token": token.group(1)}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A stranger on the probed port must not bounce us onto some other server that happens to answer."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def running_instance(tries=1, pause=0.05, timeout=0.4):
    """Base URL of an Input Overlay that is already serving, or None.

    The port comes from the redirect file, not from the default. The answer has to be our app id, the same token
    the file carries, and the same port. Anything else (a closed port, a foreign program, another user's copy) is
    not us.
    """
    for i in range(max(1, tries)):
        found = _probe_instance(timeout)
        if found:
            return found
        if i + 1 < tries:
            time.sleep(pause)
    return None


def _probe_instance(timeout):
    try:
        text = obs_redirect_path().read_text(encoding="utf-8")
    except OSError:
        return None
    info = parse_obs_redirect(text)
    if not info:
        return None
    url = f"{info['scheme']}://127.0.0.1:{info['port']}/api/id"
    handlers = [_NoRedirect]
    if info["scheme"] == "https":
        # The probe only checks that this PC's own server wrote the file. The certificate may be one the user made.
        handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(url, timeout=timeout) as r:
            data = json.loads(r.read(4096).decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("app") != APP_ID or data.get("token") != info["token"] or data.get("port") != info["port"]:
        return None
    return f"{info['scheme']}://127.0.0.1:{info['port']}"


class InstanceLock:
    """One running copy. A Windows named mutex, or a lock file everywhere else (tests run on Linux).

    Held until the process exits, including a crash: the OS drops the mutex handle and the flock with the process.
    """

    def __init__(self, path):
        self.path = Path(path)
        self.fd = None
        self.mutex = None
        self._kernel32 = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            return self._acquire_mutex()
        return self._acquire_flock()

    def _acquire_flock(self):
        import fcntl
        self.fd = open(self.path, "a+")
        try:
            fcntl.flock(self.fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fd.close()
            self.fd = None
            return False
        self.fd.seek(0)
        self.fd.truncate()
        self.fd.write(str(os.getpid()))
        self.fd.flush()
        return True

    def _acquire_mutex(self):
        # Local\ is per logged-in session, so no administrator rights, and a second account can run its own copy.
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
        kernel32.CreateMutexW.restype = wt.HANDLE
        kernel32.CloseHandle.argtypes = [wt.HANDLE]
        kernel32.CloseHandle.restype = wt.BOOL
        handle = kernel32.CreateMutexW(None, True, "Local\\InputOverlay")
        if not handle:
            return True                               # the mutex could not be created; don't refuse to start
        if ctypes.get_last_error() == 183:            # ERROR_ALREADY_EXISTS: another copy holds it
            kernel32.CloseHandle(handle)
            return False
        self.mutex = handle
        self._kernel32 = kernel32
        return True

    def release(self):
        if self.fd is not None:
            import fcntl
            with contextlib.suppress(OSError):
                fcntl.flock(self.fd.fileno(), fcntl.LOCK_UN)
            self.fd.close()
            self.fd = None
        if self.mutex:
            self._kernel32.CloseHandle(self.mutex)
            self.mutex = None


def claim_instance(wait_tries=25, pause=0.05):
    """'open' and a base URL if we are already serving, 'busy' if another copy is starting, otherwise 'start'.

    'start' means this process now holds the single-instance lock and should bind the server.
    """
    found = running_instance()
    if found:
        return "open", found
    lock = InstanceLock(config.APP_DIR / "instance.lock")
    if not lock.acquire():
        found = running_instance(tries=wait_tries, pause=pause)
        if found:
            return "open", found
        return "busy", ("Input Overlay looks like it is already starting. "
                        "If nothing opened, quit the other copy from the tray icon and start this one again.")
    found = running_instance()
    if found:
        lock.release()
        return "open", found
    global _held_lock
    _held_lock = lock
    return "start", None


def release_instance():
    """Drop the single-instance lock. The running program keeps it; tests give it back."""
    global _held_lock
    if _held_lock is not None:
        _held_lock.release()
        _held_lock = None


def may_pick_port(args):
    """An explicit --port is a promise, and a second PC cannot follow the local redirect file, so neither may move."""
    if getattr(args, "port_explicit", False):
        return False
    if getattr(args, "allow_lan", None):
        return False
    return True


def address_in_use(exc):
    """True for 'this port is taken' on Linux (EADDRINUSE) and Windows (WSAEADDRINUSE, 10048)."""
    if not isinstance(exc, OSError):
        return False
    if exc.errno == errno.EADDRINUSE:
        return True
    return getattr(exc, "winerror", None) == 10048


def port_taken_message(args):
    port = args.port
    if getattr(args, "allow_lan", None):
        return (f"Port {port} is already in use. With LAN access on, Input Overlay will not pick another port: "
                f"the other PC has this port in its Browser Source address and cannot follow the local redirect file. "
                f"Free the port, or start again with a different --port.")
    if getattr(args, "port_explicit", False):
        return (f"Port {port} is already in use. You set it with --port, so Input Overlay will not pick another port. "
                f"Free the port, or leave --port off and the program will choose a free one. "
                f"OBS can keep using the local file address.")
    return f"Port {port} is already in use."


def socket_port(site):
    """The port the listening socket actually got, read back after bind (port 0 is not a real port)."""
    socks = site._server.sockets if site._server is not None else None
    if not socks:
        raise RuntimeError("the server started without a socket")
    port = socks[0].getsockname()[1]
    if not port:
        raise RuntimeError("the server started but the socket has no port")
    return port


def open_listen_socket(host, port):
    """A bound, listening socket. Port 0 lets the OS pick a free one; the real port is on the socket afterwards."""
    family = socket.AF_INET6 if host and ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if sys.platform != "win32":
            # The same default asyncio uses on Unix, so a restart can bind again once the old socket is gone.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(128)
        sock.setblocking(False)                    # the event loop requires this when it is handed a socket
        return sock
    except BaseException:
        sock.close()
        raise


def choose_listen_socket(args):
    """The socket we will serve on: the requested port, or a free one when that port is taken and we may move."""
    try:
        return open_listen_socket(args.host, args.port)
    except OSError as e:
        if not address_in_use(e):
            raise
        if not may_pick_port(args):
            raise SystemExit(port_taken_message(args)) from None
        return open_listen_socket(args.host, 0)


def build_app(args):
    app = web.Application(middlewares=[security_headers, guard])
    app[CONFIG] = config.shared()
    app[THEMES] = themes.Themes(ROOT / "themes")
    app[THEMES].ensure_user_dir()          # so the themes folder (and its README) exists for people to drop themes into
    app[LOOPBACK_ONLY] = args.host in LOOPBACK
    app.add_routes([web.get("/", static_page("index.html")), web.get("/settings", static_page("settings.html")),
                    web.get("/index.html", static_page("index.html")), web.get("/settings.html", static_page("settings.html")),
                    web.get("/ws", ws_handler), web.get("/api/presets", api_list), web.put("/api/settings", api_put_settings),
                    web.get("/api/themes", api_themes), web.post("/api/themes/open", api_open_themes),
                    web.get("/api/update", api_update), web.post("/api/update/check", api_update_check),
                    web.get("/api/id", api_id), web.get("/api/lan", api_lan),
                    web.get("/themes/{id}/{path:.+}", theme_file),
                    web.put("/api/presets/{name}", api_put), web.delete("/api/presets/{name}", api_delete),
                    web.route("*", "/api/switch", api_switch), web.route("*", "/api/switch/{name}", api_switch),
                    web.route("*", "/api/next", api_next), web.route("*", "/api/prev", api_prev),
                    web.route("*", "/api/gyro", api_gyro), web.route("*", "/api/gyro/{kind}", api_gyro),
                    web.route("*", "/api/gyro/{kind}/{action}", api_gyro)])
    app.router.add_static("/", ROOT)
    return app


async def start_site(args):
    """Check the network options, bind (with the free-port fallback), and write the OBS redirect file.

    The port is read off the socket before the server starts answering, and stored for URLs, /api/id, the CSP
    and the Host guard. Returns the runner. The caller closes it. On any failure the runner is closed here,
    so a taken --port does not leave a socket behind.
    """
    problem = lan_setup(args)
    if problem:
        raise SystemExit(problem)
    token = secrets.token_hex(16)
    sock = choose_listen_socket(args)
    # getsockname is the port the OS actually assigned. Port 0 above is never this value.
    port = sock.getsockname()[1]
    runner = None
    try:
        app = build_app(args)
        app[INSTANCE_TOKEN] = token
        app[BOUND_PORT] = port
        LAN["port"] = port
        args.port = port
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.SockSite(runner, sock, ssl_context=LAN["ssl"])
        await site.start()
        # Read it again from the serving socket, in case the loop reported a different one.
        serving = socket_port(site)
        if serving != port:
            app[BOUND_PORT] = serving
            LAN["port"] = serving
            args.port = serving
            port = serving
        scheme = "https" if LAN["ssl"] else "http"
        write_obs_redirect(port, scheme, token)
    except BaseException:
        if runner is not None:
            with contextlib.suppress(Exception):
                await runner.cleanup()
        else:
            with contextlib.suppress(OSError):
                sock.close()
        raise
    return runner


def _start_input_threads(args):
    if sys.platform == "win32":
        keyboard.Listener(on_press=on_press, on_release=on_release, win32_event_filter=kb_filter).start()
        mouse.Listener(on_click=on_click, on_scroll=on_scroll).start()
        threading.Thread(target=raw_mouse_thread, daemon=True).start()
    else:
        threading.Thread(target=linux_input_thread, daemon=True).start()
    threading.Thread(target=gamepad_thread, args=(args.pad,), daemon=True).start()


def _print_banner(args):
    scheme = "https" if LAN["ssl"] else "http"
    shown = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    print(f"Input Overlay running.\n"
          f"  Settings: {scheme}://{shown}:{args.port}/settings\n"
          f"  OBS file: {obs_file_url()}  (use this as the Browser Source; it follows the port)")
    if LAN["networks"]:
        print(f"LAN access is ON. Allowed: {', '.join(str(n) for n in LAN['networks'])}. Other PCs open one of these links (they carry the secret):")
        for h in local_addresses(args.host):
            print(f"    {scheme}://{h}:{args.port}/?token={LAN['token']}")
        if not LAN["ssl"]:
            print("  The traffic is not encrypted: use a direct cable, a VPN or --tls-cert/--tls-key if others share your network (see the README).")
    print("Press Ctrl+C to stop.")


async def serve(args):
    """Bind, capture input, and serve until cancelled. Does not decide whether another copy is already running."""
    global _site_runner
    _site_runner = await start_site(args)
    hub.loop = asyncio.get_running_loop()
    hub.queue = asyncio.Queue()

    def quiet_resets(loop, context):
        """A browser or OBS dropping its connection makes Windows' asyncio log a ConnectionResetError traceback every time: nothing to act on."""
        if not isinstance(context.get("exception"), ConnectionResetError):
            loop.default_exception_handler(context)
    hub.loop.set_exception_handler(quiet_resets)

    _start_input_threads(args)
    _print_banner(args)
    ready = getattr(args, "ready", None)
    if ready is not None:
        ready.set()
    tasks = [broadcaster(), motion_flusher(), update_checker()]
    if sys.platform == "win32":
        tasks.append(stuck_key_sweeper())             # Windows hooks can miss a key-up; XInput2 on Linux reports every release
    await asyncio.gather(*tasks)


async def main(args):
    action, info = claim_instance()
    if action == "open":
        raise SystemExit("already-running " + info)
    if action == "busy":
        raise SystemExit(info)
    await serve(args)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    add_network_args(p)
    # The global hook threads can keep the process alive after Ctrl+C, so exit hard.
    signal.signal(signal.SIGINT, lambda *_: os._exit(0))
    if hasattr(signal, "SIGBREAK"):                 # Windows console break; Linux has no equivalent
        signal.signal(signal.SIGBREAK, lambda *_: os._exit(0))
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main(p.parse_args()))
