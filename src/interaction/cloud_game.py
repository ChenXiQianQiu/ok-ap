"""ok-script capture and input for the private cloud game window."""

import math
import threading
import time

from ok.device.capture import BaseCaptureMethod
from ok.device.interaction import BaseInteraction


class CloudCapture(BaseCaptureMethod):
    name = "CloudStream"
    exit_event: threading.Event

    def __init__(self, window, exit_event: threading.Event | None, session):
        super().__init__()
        self.hwnd_window = window
        self.exit_event = exit_event if exit_event is not None else threading.Event()
        self.session = session
        self._size = (1920, 1080)

    def connected(self):
        return self.hwnd_window.hwnd == self.session.hwnd and self.session.connected()

    def clickable(self):
        return self.connected()

    def get_abs_cords(self, x, y):
        return self.hwnd_window.get_abs_cords(x, y)

    def do_get_frame(self):
        return self.do_get_frame_wait(0)

    def do_get_frame_wait(self, timeout):
        return self.session.frame(timeout) if self.connected() else None


_KEYS = {
    "esc": ("Escape", "Escape", 27), "enter": ("Enter", "Enter", 13),
    "space": (" ", "Space", 32), "tab": ("Tab", "Tab", 9),
    "up": ("ArrowUp", "ArrowUp", 38), "down": ("ArrowDown", "ArrowDown", 40),
    "left": ("ArrowLeft", "ArrowLeft", 37), "right": ("ArrowRight", "ArrowRight", 39),
    "backspace": ("Backspace", "Backspace", 8), "delete": ("Delete", "Delete", 46),
    "home": ("Home", "Home", 36), "end": ("End", "End", 35),
    "pageup": ("PageUp", "PageUp", 33), "pagedown": ("PageDown", "PageDown", 34),
    "/": ("/", "Slash", 191), "`": ("`", "Backquote", 192),
    ",": (",", "Comma", 188), ".": (".", "Period", 190),
    "-": ("-", "Minus", 189), "=": ("=", "Equal", 187),
}
_MODIFIERS = {"Alt": 1, "Control": 2, "Shift": 8}
for short, name, vk in (("alt", "Alt", 18), ("ctrl", "Control", 17), ("shift", "Shift", 16)):
    for prefix, side in (("", "Left"), ("l", "Left"), ("r", "Right")):
        _KEYS[prefix + short] = name, name + side, vk
_KEYS["escape"] = _KEYS["esc"]


def key_fields(key):
    key = str(key).lower()
    if key in _KEYS:
        return _KEYS[key]
    if len(key) == 1 and key.isascii() and key.isalnum():
        return key, ("Digit" if key.isdigit() else "Key") + key.upper(), ord(key.upper())
    if key.startswith("f") and key[1:].isdigit() and 1 <= int(key[1:]) <= 24:
        return key.upper(), key.upper(), 111 + int(key[1:])
    raise ValueError(f"云游戏不支持此按键 {key!r}")


class CloudInteraction(BaseInteraction):
    def __init__(self, capture, hwnd_window):
        super().__init__(capture)
        self.hwnd_window = hwnd_window
        self.lock = threading.RLock()
        self.keys = {}
        self.key_deadlines = {}
        self._route_checks = {}
        self._suspended = {}
        self._releasing_keys = set()
        self.buttons = set()
        self._releasing_buttons = set()
        self.position = (960, 540)

    @property
    def background_route_hwnd(self):
        return self.capture.session.hwnd if self.capture and self.capture.connected() else None

    def _call(self, op, **args):
        if self.capture is None or not self.capture.connected():
            raise ConnectionError("云游戏窗口尚未连接")
        delivered = self.capture.session.call(op, **args)
        if delivered is None and "key_deadline" in args:
            return False
        if not delivered:
            raise RuntimeError("云串流未就绪或点击位置被官网控件遮挡")
        return True

    def _modifiers(self, keys):
        mask = 0
        for code, key in keys.items():
            deadline = self.key_deadlines.get(code)
            if code not in self._releasing_keys and (deadline is None or time.monotonic() < deadline):
                mask |= _MODIFIERS.get(key, 0)
        return mask

    def send_key_down(self, key, activate=True, *, max_hold=None, can_move=None):
        expires = None if max_hold is None else time.monotonic() + max_hold
        with self.lock:
            return self._press_key(key, expires, can_move=can_move)

    def hold_route_key(self, key, until, *, can_move=None):
        with self.lock:
            return self._press_key(key, until, keep_held=True, can_move=can_move)

    def _press_key(self, key, expires, *, keep_held=False, can_move=None):
        name, code, vk = key_fields(key)
        self._suspended.pop(code, None)
        if code in self._releasing_keys:
            self.send_key_up(key)  # Confirm the previous release before a fresh press.
        if can_move is not None and not can_move():
            return False
        keys = {**self.keys, code: name}
        limit = {} if expires is None else {"key_deadline": expires}
        if keep_held:
            limit["keepHeld"] = True
        if not self._call("key", type="keyDown", key=name, code=code, windowsVirtualKeyCode=vk,
                          modifiers=self._modifiers(keys), autoRepeat=code in self.keys, **limit):
            return False
        self.keys = keys
        self._route_checks[code] = can_move
        if expires is None:
            self.key_deadlines.pop(code, None)
        else:
            self.key_deadlines[code] = expires
        return True

    def send_key_up(self, key):
        name, code, vk = key_fields(key)
        with self.lock:
            self._suspended.pop(code, None)
            if code in self.keys:
                keys = self.keys.copy()
                del keys[code]
                self._releasing_keys.add(code)
                self._call("key", type="keyUp", key=name, code=code, windowsVirtualKeyCode=vk,
                           modifiers=self._modifiers(keys))
                self.keys = keys
                self.key_deadlines.pop(code, None)
                self._route_checks.pop(code, None)
                self._releasing_keys.remove(code)

    def send_key(self, key, down_time=0.02):
        with self.lock:
            self.send_key_down(key)
            try:
                time.sleep(down_time)
            finally:
                self.send_key_up(key)

    def input_text(self, text):
        self._call("text", text=text)

    def _mouse(self, event, x, y, button=None, **extra):
        bits = {"left": 1, "right": 2, "middle": 4}
        held = self.buttons.copy()
        if event == "mousePressed":
            held.add(button)
        elif event == "mouseReleased":
            held.discard(button)
        fields = {"x": round(x), "y": round(y), "buttons": sum(bits[b] for b in held - self._releasing_buttons),
                  "modifiers": self._modifiers(self.keys), **extra}
        if button:
            fields["button"] = button
        self._call("mouse", type=event, **fields)
        self.buttons = held
        self.position = fields["x"], fields["y"]

    def move(self, x, y):
        with self.lock:
            self._mouse("mouseMoved", x, y, next(iter(self.buttons - self._releasing_buttons), None))

    def mouse_down(self, x=-1, y=-1, name=None, key="left"):
        with self.lock:
            if key in self._releasing_buttons:
                self.mouse_up(key=key)
            # Combat clicks without coordinates act along the current view. Moving
            # to the center first would undo the preceding target-search camera turn.
            if x >= 0 and y >= 0 and (x, y) != self.position:
                self.move(x, y)
            self._mouse("mousePressed", *self.position, key, clickCount=1)

    def mouse_up(self, name=None, key="left"):
        with self.lock:
            if key in self.buttons:
                self._releasing_buttons.add(key)
                self._mouse("mouseReleased", *self.position, key, clickCount=1)
                self._releasing_buttons.remove(key)

    def click(self, x=-1, y=-1, move_back=False, name=None, move=True, down_time=0.02, key="left"):
        with self.lock:
            self.mouse_down(x, y, key=key)
            try:
                time.sleep(down_time)
            finally:
                self.mouse_up(key=key)

    def scroll(self, x, y, scroll_amount):
        with self.lock:
            self.move(x, y)
            self._mouse("mouseWheel", x, y, deltaX=0, deltaY=-120 * scroll_amount)

    def drag_to(self, start, end, duration):
        with self.lock:
            self.move(*start)
            steps = max(1, math.ceil(duration * 45))
            began = time.monotonic()
            for i in range(1, steps + 1):
                t = i / steps
                time.sleep(max(0, began + t * duration - time.monotonic()))
                self.move(*(round(a + (b - a) * t) for a, b in zip(start, end, strict=True)))

    def swipe(self, from_x, from_y, to_x, to_y, duration, settle_time=0):
        with self.lock:
            self.mouse_down(from_x, from_y)
            try:
                self.drag_to((from_x, from_y), (to_x, to_y), duration / 1000)
                time.sleep(settle_time)
            finally:
                self.mouse_up()

    def _recenter_camera(self):
        # The streamed PC client releases movement when its Alt cursor opens.
        ticket = object()
        with self.lock:
            movement = [(code, key, self.key_deadlines.get(code), self._route_checks.get(code))
                        for code, key in self.keys.items()
                        if code in ("KeyW", "KeyA", "KeyS", "KeyD") and code not in self._releasing_keys]
            for code, key, _, _ in movement:
                self.send_key_up(key)
                self._suspended[code] = ticket
            own_alt = not (self._modifiers(self.keys) & 1)
            if own_alt:
                self.send_key_down("alt")
        try:
            time.sleep(0.18)
            self.move(960, 540)
            time.sleep(0.15)
        finally:
            if own_alt:
                self.send_key_up("alt")
        time.sleep(0.12)
        with self.lock:
            for code, key, expires, can_move in movement:
                if self._suspended.get(code) is ticket:
                    del self._suspended[code]
                    if expires is None or time.monotonic() < expires:
                        self._press_key(key, expires, can_move=can_move)

    def delta(self, dx, dy, steps, delay):
        steps = max(1, steps, math.ceil(max(abs(dx), abs(dy)) / 450))
        for i in range(1, steps + 1):
            sx = round(dx * i / steps) - round(dx * (i - 1) / steps)
            sy = round(dy * i / steps) - round(dy * (i - 1) / steps)
            x, y = self.position
            if not (0 <= x + sx < 1920 and 0 <= y + sy < 1080):
                self._recenter_camera()
                x, y = self.position
            self.move(x + sx, y + sy)
            time.sleep(delay)
        return True

    def release_inputs(self):
        with self.lock:
            self._call("release")
            self._clear_inputs()

    def _clear_inputs(self):
        self.keys.clear()
        self.key_deadlines.clear()
        self._route_checks.clear()
        self._suspended.clear()
        self._releasing_keys.clear()
        self.buttons.clear()
        self._releasing_buttons.clear()

    def on_destroy(self):
        with self.lock:
            if self.capture and self.capture.session.connected():
                self.release_inputs()
            else:
                self._clear_inputs()
