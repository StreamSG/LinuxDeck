"""Cross-desktop MPRIS2 media controls, kernel /dev/uinput virtual keyboard, and async command runner."""

from __future__ import annotations

import fcntl
import logging
import os
import shutil
import struct
import subprocess
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

# Linux uinput ioctl constants (<linux/uinput.h> & <linux/input-event-codes.h>)
UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_DEV_SETUP = 0x405C5503
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502

EV_SYN = 0x00
EV_KEY = 0x01
SYN_REPORT = 0x00
BUS_USB = 0x03

# Standard Linux input event keycodes (evdev)
LINUX_KEYCODES: dict[str, int] = {
    "esc": 1,
    "escape": 1,
    "1": 2,
    "2": 3,
    "3": 4,
    "4": 5,
    "5": 6,
    "6": 7,
    "7": 8,
    "8": 9,
    "9": 10,
    "0": 11,
    "minus": 12,
    "-": 12,
    "equal": 13,
    "=": 13,
    "backspace": 14,
    "tab": 15,
    "q": 16,
    "w": 17,
    "e": 18,
    "r": 19,
    "t": 20,
    "y": 21,
    "u": 22,
    "i": 23,
    "o": 24,
    "p": 25,
    "lbracket": 26,
    "[": 26,
    "rbracket": 27,
    "]": 27,
    "enter": 28,
    "return": 28,
    "lctrl": 29,
    "ctrl": 29,
    "a": 30,
    "s": 31,
    "d": 32,
    "f": 33,
    "g": 34,
    "h": 35,
    "j": 36,
    "k": 37,
    "l": 38,
    "semicolon": 39,
    ";": 39,
    "apostrophe": 40,
    "'": 40,
    "grave": 41,
    "`": 41,
    "lshift": 42,
    "shift": 42,
    "backslash": 43,
    "\\": 43,
    "z": 44,
    "x": 45,
    "c": 46,
    "v": 47,
    "b": 48,
    "n": 49,
    "m": 50,
    "comma": 51,
    ",": 51,
    "dot": 52,
    "period": 52,
    ".": 52,
    "slash": 53,
    "/": 53,
    "rshift": 54,
    "kpasterisk": 55,
    "np_multiply": 55,
    "numpad_multiply": 55,
    "lalt": 56,
    "alt": 56,
    "space": 57,
    "capslock": 58,
    "f1": 59,
    "f2": 60,
    "f3": 61,
    "f4": 62,
    "f5": 63,
    "f6": 64,
    "f7": 65,
    "f8": 66,
    "f9": 67,
    "f10": 68,
    "numlock": 69,
    "scrolllock": 70,
    "kp7": 71,
    "np_7": 71,
    "numpad7": 71,
    "kp8": 72,
    "np_8": 72,
    "numpad8": 72,
    "kp9": 73,
    "np_9": 73,
    "numpad9": 73,
    "kpminus": 74,
    "np_subtract": 74,
    "kp4": 75,
    "np_4": 75,
    "numpad4": 75,
    "kp5": 76,
    "np_5": 76,
    "numpad5": 76,
    "kp6": 77,
    "np_6": 77,
    "numpad6": 77,
    "kpplus": 78,
    "np_add": 78,
    "kp1": 79,
    "np_1": 79,
    "numpad1": 79,
    "kp2": 80,
    "np_2": 80,
    "numpad2": 80,
    "kp3": 81,
    "np_3": 81,
    "numpad3": 81,
    "kp0": 82,
    "np_0": 82,
    "numpad0": 82,
    "kpdot": 83,
    "np_period": 83,
    "f11": 87,
    "f12": 88,
    "kpenter": 96,
    "np_enter": 96,
    "rctrl": 97,
    "kpslash": 98,
    "np_divide": 98,
    "ralt": 100,
    "home": 102,
    "up": 103,
    "pageup": 104,
    "pgup": 104,
    "left": 105,
    "right": 106,
    "end": 107,
    "down": 108,
    "pagedown": 109,
    "pgdn": 109,
    "insert": 110,
    "ins": 110,
    "delete": 111,
    "del": 111,
    "super": 125,
    "meta": 125,
    "win": 125,
}


def parse_keybind_combo(spec: str) -> tuple[list[int], float]:
    """Parse a keybind string (e.g. 'F1', 'LAlt+X', 'Hold:B', 'Hold2.1:M', 'kb1_np_3') into (keycodes, hold_seconds)."""
    s = spec.strip()
    if not s:
        return [], 0.055

    hold_sec = 0.055
    lower = s.lower()
    if lower.startswith("hold") and ":" in lower:
        prefix_part, rest = s.split(":", 1)
        dur_str = prefix_part[4:].strip().rstrip("s")
        if not dur_str:
            hold_sec = 0.65
            s = rest.strip()
        else:
            try:
                hold_sec = max(0.055, min(10.0, float(dur_str)))
                s = rest.strip()
            except ValueError:
                pass
    elif lower.endswith(":hold"):
        hold_sec = 0.65
        s = s[:-5].strip()

    if s.lower().startswith("kb1_"):
        s = s[4:].strip()

    parts = [p.strip().lower() for p in s.split("+") if p.strip()]
    codes: list[int] = []
    for p in parts:
        if p.startswith("kb1_"):
            p = p[4:]
        code = LINUX_KEYCODES.get(p)
        if code is not None and code not in codes:
            codes.append(code)
    return codes, hold_sec


def format_keybind_badge(spec: str) -> str:
    """Format a keybind spec into a concise, readable tile subtitle (e.g. 'ALT+X', 'F1', '[', 'NP3')."""
    s = spec.strip()
    if not s:
        return "KEY"
    prefix = ""
    low = s.lower()
    if low.startswith("hold") and ":" in low:
        prefix_part, rest = s.split(":", 1)
        dur_str = prefix_part[4:].strip().rstrip("s")
        if not dur_str or dur_str.replace(".", "", 1).isdigit():
            prefix = "HOLD "
            s = rest.strip()
    elif low.endswith(":hold"):
        prefix = "HOLD "
        s = s[:-5].strip()
    if s.lower().startswith("kb1_"):
        s = s[4:].strip()

    replacements = {
        "LALT": "ALT",
        "RALT": "RALT",
        "LCTRL": "CTRL",
        "RCTRL": "RCTRL",
        "LSHIFT": "SHIFT",
        "RSHIFT": "RSHIFT",
        "LBRACKET": "[",
        "RBRACKET": "]",
        "APOSTROPHE": "'",
        "BACKSPACE": "BKSP",
        "KPASTERISK": "NP*",
        "KPSLASH": "NP/",
        "KPMINUS": "NP-",
        "KPPLUS": "NP+",
    }
    parts = [p.strip().upper() for p in s.split("+") if p.strip()]
    out_parts = []
    for p in parts:
        if p.startswith("NP_"):
            p = "NP" + p[3:]
        elif p.startswith("KP") and len(p) == 3 and p[2].isdigit():
            p = "NP" + p[2]
        out_parts.append(replacements.get(p, p))
    return (prefix + "+".join(out_parts))[:11]


class MediaAndSystemActions:
    """Executes MPRIS2 media commands, kernel uinput virtual keystrokes, and desktop commands."""

    def __init__(self) -> None:
        self.playing = False
        self.track_title = "Media"
        self._cached_service: Optional[str] = None
        self._has_playerctl = shutil.which("playerctl") is not None
        self._qdbus_bin = (
            shutil.which("qdbus6")
            or shutil.which("qdbus-qt6")
            or shutil.which("qdbus")
            or ""
        )
        self._has_gdbus = shutil.which("gdbus") is not None
        self._last_poll = 0.0

        self._uinput_fd: Optional[int] = None
        self._uinput_lock = threading.Lock()
        self._init_uinput_keyboard()

    def _init_uinput_keyboard(self) -> bool:
        """Create a persistent kernel virtual keyboard via /dev/uinput for Wayland/XWayland/Wine games."""
        if self._uinput_fd is not None:
            return True
        if not os.path.exists("/dev/uinput"):
            return False
        try:
            fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_SYN)
            for code in set(LINUX_KEYCODES.values()):
                fcntl.ioctl(fd, UI_SET_KEYBIT, code)
            setup = struct.pack(
                "<HHHH80sI",
                BUS_USB,
                0x1532,
                0x0D06,
                1,
                b"LinuxDeck Virtual Keyboard",
                0,
            )
            fcntl.ioctl(fd, UI_DEV_SETUP, setup)
            fcntl.ioctl(fd, UI_DEV_CREATE)
            self._uinput_fd = fd
            return True
        except Exception as exc:
            logger.debug("Could not initialize /dev/uinput virtual keyboard: %s", exc)
            return False

    def close(self) -> None:
        """Destroy the persistent /dev/uinput virtual keyboard cleanly."""
        with self._uinput_lock:
            if self._uinput_fd is not None:
                try:
                    fcntl.ioctl(self._uinput_fd, UI_DEV_DESTROY)
                except Exception:
                    pass
                try:
                    os.close(self._uinput_fd)
                except Exception:
                    pass
                self._uinput_fd = None

    def _emit_uinput(self, ev_type: int, code: int, value: int) -> None:
        if self._uinput_fd is None:
            return
        now = time.time()
        sec = int(now)
        usec = int((now - sec) * 1_000_000)
        pkt = struct.pack("llHHi", sec, usec, ev_type, code, value)
        os.write(self._uinput_fd, pkt)

    def send_keybind(self, combo_str: str) -> bool:
        """Send a keystroke or key combo synchronously via /dev/uinput (with xdotool fallback)."""
        codes, hold_sec = parse_keybind_combo(combo_str)
        if not codes:
            return False

        with self._uinput_lock:
            if self._uinput_fd is None and not self._init_uinput_keyboard():
                return self._fallback_send_keybind(combo_str)
            try:
                # Press modifiers first, then final key
                for code in codes[:-1]:
                    self._emit_uinput(EV_KEY, code, 1)
                if len(codes) > 1:
                    self._emit_uinput(EV_SYN, SYN_REPORT, 0)
                    time.sleep(0.025)

                self._emit_uinput(EV_KEY, codes[-1], 1)
                self._emit_uinput(EV_SYN, SYN_REPORT, 0)

                time.sleep(hold_sec)

                # Release in reverse order
                self._emit_uinput(EV_KEY, codes[-1], 0)
                if len(codes) > 1:
                    self._emit_uinput(EV_SYN, SYN_REPORT, 0)
                    time.sleep(0.020)
                    for code in reversed(codes[:-1]):
                        self._emit_uinput(EV_KEY, code, 0)
                self._emit_uinput(EV_SYN, SYN_REPORT, 0)
                return True
            except Exception as exc:
                logger.error("uinput keybind %r failed: %s", combo_str, exc)
                return False

    @staticmethod
    def _fallback_send_keybind(combo_str: str) -> bool:
        if shutil.which("xdotool"):
            try:
                subprocess.Popen(
                    ["xdotool", "key", combo_str],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            except Exception:
                pass
        return False

    def send_keybind_async(self, combo_str: str) -> None:
        """Trigger a virtual keystroke or combo on a daemon thread without blocking hardware loop."""
        if not combo_str.strip():
            return
        threading.Thread(
            target=self.send_keybind,
            args=(combo_str,),
            name="LinuxDeckKeybind",
            daemon=True,
        ).start()

    def _find_mpris_service(self) -> Optional[str]:
        if self._qdbus_bin:
            try:
                out = subprocess.check_output(
                    [self._qdbus_bin], text=True, stderr=subprocess.DEVNULL, timeout=0.6
                )
                services = [
                    s.strip()
                    for s in out.splitlines()
                    if "org.mpris.MediaPlayer2." in s
                ]
                for s in services:
                    if "kdeconnect" not in s:
                        self._cached_service = s
                        return s
                self._cached_service = services[0] if services else None
                return self._cached_service
            except Exception:
                return self._cached_service
        return self._cached_service

    def poll_media(self, force: bool = False) -> tuple[bool, str]:
        now = time.monotonic()
        if not force and (now - self._last_poll) < 1.5:
            return self.playing, self.track_title
        self._last_poll = now

        if self._has_playerctl:
            try:
                status = subprocess.check_output(
                    ["playerctl", "status"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=0.5,
                ).strip()
                self.playing = status.lower() == "playing"
                self.track_title = "Playing" if self.playing else status
                return self.playing, self.track_title
            except Exception:
                self.playing = False
                return self.playing, self.track_title

        svc = self._find_mpris_service()
        if not svc:
            self.playing = False
            self.track_title = "Idle"
            return self.playing, self.track_title

        if self._qdbus_bin:
            try:
                status = subprocess.check_output(
                    [
                        self._qdbus_bin,
                        svc,
                        "/org/mpris/MediaPlayer2",
                        "org.mpris.MediaPlayer2.Player.PlaybackStatus",
                    ],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=0.5,
                ).strip()
                self.playing = status.lower() == "playing"
                self.track_title = "Playing" if self.playing else status
            except Exception:
                self.playing = False

        return self.playing, self.track_title

    def media_command(self, method: str) -> bool:
        """Invoke an MPRIS2 Player method asynchronously: PlayPause, Next, Previous, Stop."""
        if method == "PlayPause":
            self.playing = not self.playing

        if self._has_playerctl:
            pctl_map = {
                "PlayPause": "play-pause",
                "Next": "next",
                "Previous": "previous",
                "Stop": "stop",
            }
            sub = pctl_map.get(method, "play-pause")
            try:
                subprocess.Popen(
                    ["playerctl", sub],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            except Exception:
                pass

        svc = self._cached_service or self._find_mpris_service()
        if svc and self._qdbus_bin:
            try:
                subprocess.Popen(
                    [
                        self._qdbus_bin,
                        svc,
                        "/org/mpris/MediaPlayer2",
                        f"org.mpris.MediaPlayer2.Player.{method}",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            except Exception as exc:
                logger.error("MPRIS command %s failed: %s", method, exc)
                return False

        if self._has_gdbus and svc:
            try:
                subprocess.Popen(
                    [
                        "gdbus",
                        "call",
                        "--session",
                        "--dest",
                        svc,
                        "--object-path",
                        "/org/mpris/MediaPlayer2",
                        "--method",
                        f"org.mpris.MediaPlayer2.Player.{method}",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            except Exception:
                pass
        return False

    @staticmethod
    def run_command_async(command_str: str) -> None:
        """Spawn a background shell command or desktop app."""
        if not command_str.strip():
            return
        try:
            subprocess.Popen(
                command_str,
                shell=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as exc:
            logger.error("Failed to launch command %r: %s", command_str, exc)

