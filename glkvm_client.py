#!/usr/bin/env python3
"""
GLKVM GL-RM10 Client
View the remote screen and control keyboard/mouse over the KVMD API.

Usage:
    python glkvm_client.py https://192.168.8.1 -u admin -p yourpassword

The device exposes a PiKVM-compatible KVMD API:
  - POST /api/auth/login       — authenticate, get auth_token cookie
  - WS   /api/ws?stream=0      — HID events (keyboard / mouse)
  - GET  /api/streamer/snapshot — JPEG screenshot (polled for live view)
"""

import argparse
import json
import ssl
import threading
import time
import tkinter as tk
from io import BytesIO
from typing import Optional

import requests
import urllib3
import websocket
from PIL import Image, ImageTk

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ---------------------------------------------------------------------------
# Key mapping: tkinter keysym -> Web API KeyboardEvent.code
# ---------------------------------------------------------------------------
_KEY_MAP: dict[str, str] = {
    # Control / editing
    "Return": "Enter", "BackSpace": "Backspace", "Delete": "Delete",
    "Escape": "Escape", "Tab": "Tab", "space": "Space",
    "Insert": "Insert", "caps_lock": "CapsLock",
    # Navigation
    "Up": "ArrowUp", "Down": "ArrowDown", "Left": "ArrowLeft", "Right": "ArrowRight",
    "Home": "Home", "End": "End", "Prior": "PageUp", "Next": "PageDown",
    # Function keys
    "F1": "F1", "F2": "F2", "F3": "F3", "F4": "F4",
    "F5": "F5", "F6": "F6", "F7": "F7", "F8": "F8",
    "F9": "F9", "F10": "F10", "F11": "F11", "F12": "F12",
    # Modifiers
    "Control_L": "ControlLeft", "Control_R": "ControlRight",
    "Shift_L": "ShiftLeft", "Shift_R": "ShiftRight",
    "Alt_L": "AltLeft", "Alt_R": "AltRight",
    "Super_L": "MetaLeft", "Super_R": "MetaRight",
    # System
    "Print": "PrintScreen", "Scroll_Lock": "ScrollLock",
    "Pause": "Pause", "Num_Lock": "NumLock",
    # Punctuation (unshifted)
    "grave": "Backquote", "minus": "Minus", "equal": "Equal",
    "bracketleft": "BracketLeft", "bracketright": "BracketRight",
    "backslash": "Backslash", "semicolon": "Semicolon",
    "apostrophe": "Quote", "comma": "Comma", "period": "Period",
    "slash": "Slash",
    # Punctuation (shifted) -> same physical key as unshifted
    "asciitilde": "Backquote", "exclam": "Digit1", "at": "Digit2",
    "numbersign": "Digit3", "dollar": "Digit4", "percent": "Digit5",
    "asciicircum": "Digit6", "ampersand": "Digit7", "asterisk": "Digit8",
    "parenleft": "Digit9", "parenright": "Digit0",
    "underscore": "Minus", "plus": "Equal",
    "braceleft": "BracketLeft", "braceright": "BracketRight",
    "bar": "Backslash", "colon": "Semicolon", "quotedbl": "Quote",
    "less": "Comma", "greater": "Period", "question": "Slash",
    # Numpad
    "KP_0": "Numpad0", "KP_1": "Numpad1", "KP_2": "Numpad2",
    "KP_3": "Numpad3", "KP_4": "Numpad4", "KP_5": "Numpad5",
    "KP_6": "Numpad6", "KP_7": "Numpad7", "KP_8": "Numpad8",
    "KP_9": "Numpad9", "KP_Decimal": "NumpadDecimal",
    "KP_Add": "NumpadAdd", "KP_Subtract": "NumpadSubtract",
    "KP_Multiply": "NumpadMultiply", "KP_Divide": "NumpadDivide",
    "KP_Enter": "NumpadEnter",
}


def _keysym_to_code(keysym: str) -> Optional[str]:
    """Convert a tkinter keysym to a Web API KeyboardEvent.code string."""
    if keysym in _KEY_MAP:
        return _KEY_MAP[keysym]
    if len(keysym) == 1:
        c = keysym.upper()
        if c.isalpha():
            return f"Key{c}"
        if c.isdigit():
            return f"Digit{c}"
    return None


# ---------------------------------------------------------------------------
# GLKVM low-level client
# ---------------------------------------------------------------------------

class GLKVMClient:
    """REST + WebSocket client for a GLKVM GL-RM10 (KVMD-based) device."""

    def __init__(self, host: str, username: str = "admin", password: str = "") -> None:
        self.host = host.rstrip("/")
        self.username = username
        self.password = password
        self._session = requests.Session()
        self._session.verify = False
        self._ws: Optional[websocket.WebSocket] = None
        self._ws_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    def login(self) -> bool:
        """POST /api/auth/login and store the auth_token cookie."""
        resp = self._session.post(
            f"{self.host}/api/auth/login",
            data={"user": self.username, "passwd": self.password},
        )
        return resp.status_code == 200

    # ------------------------------------------------------------------
    # WebSocket (HID)
    # ------------------------------------------------------------------

    def connect_ws(self) -> None:
        """Open the HID WebSocket.  Call after login()."""
        ws_url = (
            self.host
            .replace("https://", "wss://")
            .replace("http://", "ws://")
        ) + "/api/ws?stream=0"

        cookie_header = "; ".join(
            f"{k}={v}" for k, v in self._session.cookies.items()
        )
        self._ws = websocket.WebSocket(sslopt={"cert_reqs": ssl.CERT_NONE})
        self._ws.connect(
            ws_url,
            header={
                "Cookie": cookie_header,
                "X-KVMD-User": self.username,
                "X-KVMD-Passwd": self.password,
            },
        )

    def _ws_send(self, msg: dict) -> None:
        with self._ws_lock:
            if self._ws:
                try:
                    self._ws.send(json.dumps(msg))
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # HID event helpers
    # ------------------------------------------------------------------

    def send_key(self, code: str, state: bool) -> None:
        """Send a key-down (state=True) or key-up (state=False) event."""
        self._ws_send({"event_type": "key", "event": {"key": code, "state": state}})

    def send_mouse_move(self, x: int, y: int) -> None:
        """Send absolute mouse position.  x,y in [-32767, 32767]; (0,0) = centre."""
        self._ws_send({"event_type": "mouse_move", "event": {"to": {"x": x, "y": y}}})

    def send_mouse_button(self, button: str, state: bool) -> None:
        """Send a mouse button press/release.  button: 'left' | 'right' | 'middle'."""
        self._ws_send({"event_type": "mouse_button",
                        "event": {"button": button, "state": state}})

    def send_mouse_wheel(self, dx: int = 0, dy: int = 0) -> None:
        """Send a mouse-wheel scroll delta."""
        self._ws_send({"event_type": "mouse_wheel", "event": {"delta": {"x": dx, "y": dy}}})

    # ------------------------------------------------------------------
    # Screen capture
    # ------------------------------------------------------------------

    def get_snapshot(self) -> Optional[Image.Image]:
        """GET /api/streamer/snapshot and return a PIL Image, or None on error."""
        try:
            resp = self._session.get(f"{self.host}/api/streamer/snapshot", timeout=5)
            if resp.status_code == 200:
                return Image.open(BytesIO(resp.content))
        except Exception:
            pass
        return None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        with self._ws_lock:
            if self._ws:
                try:
                    self._ws.close()
                except Exception:
                    pass
                self._ws = None


# ---------------------------------------------------------------------------
# Tkinter viewer / controller
# ---------------------------------------------------------------------------

class GLKVMViewer:
    """
    A tkinter window that polls the device for JPEG frames (~20 FPS) and
    forwards all keyboard and mouse events as KVMD HID messages.
    """

    _BTN_MAP = {1: "left", 2: "middle", 3: "right"}

    def __init__(self, client: GLKVMClient, width: int = 1280, height: int = 720) -> None:
        self.client = client
        self._running = False

        self.root = tk.Tk()
        self.root.title(f"GLKVM — {client.host}")
        self.root.resizable(True, True)

        self._status = tk.StringVar(value="Connecting…")
        tk.Label(
            self.root, textvariable=self._status,
            bd=1, relief=tk.SUNKEN, anchor=tk.W, font=("Helvetica", 9),
        ).pack(side=tk.BOTTOM, fill=tk.X)

        self.canvas = tk.Canvas(
            self.root, width=width, height=height,
            bg="black", cursor="none", highlightthickness=0,
        )
        self.canvas.pack(fill=tk.BOTH, expand=True)

        # Mouse events
        self.canvas.bind("<Motion>", self._on_mouse_move)
        self.canvas.bind("<ButtonPress>", self._on_btn_press)
        self.canvas.bind("<ButtonRelease>", self._on_btn_release)
        self.canvas.bind("<MouseWheel>", self._on_wheel)       # Windows / macOS
        self.canvas.bind("<Button-4>", lambda _e: client.send_mouse_wheel(dy=3))   # Linux up
        self.canvas.bind("<Button-5>", lambda _e: client.send_mouse_wheel(dy=-3))  # Linux down

        # Keyboard events (bound to root so they fire even without canvas focus)
        self.root.bind("<KeyPress>", self._on_key_press)
        self.root.bind("<KeyRelease>", self._on_key_release)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._photo: Optional[ImageTk.PhotoImage] = None
        self._img_id: Optional[int] = None

    # ------------------------------------------------------------------
    # Coordinate helpers
    # ------------------------------------------------------------------

    def _to_hid(self, cx: int, cy: int) -> tuple[int, int]:
        """Map canvas pixel coords to HID absolute range [-32767, 32767]."""
        w = max(1, self.canvas.winfo_width())
        h = max(1, self.canvas.winfo_height())
        x = int((cx / w) * 65534 - 32767)
        y = int((cy / h) * 65534 - 32767)
        return max(-32767, min(32767, x)), max(-32767, min(32767, y))

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    def _on_mouse_move(self, e: tk.Event) -> None:
        x, y = self._to_hid(e.x, e.y)
        self.client.send_mouse_move(x, y)

    def _on_btn_press(self, e: tk.Event) -> None:
        btn = self._BTN_MAP.get(e.num)
        if btn:
            self.client.send_mouse_button(btn, True)

    def _on_btn_release(self, e: tk.Event) -> None:
        btn = self._BTN_MAP.get(e.num)
        if btn:
            self.client.send_mouse_button(btn, False)

    def _on_wheel(self, e: tk.Event) -> None:
        self.client.send_mouse_wheel(dy=3 if e.delta > 0 else -3)

    def _on_key_press(self, e: tk.Event) -> None:
        code = _keysym_to_code(e.keysym)
        if code:
            self.client.send_key(code, True)

    def _on_key_release(self, e: tk.Event) -> None:
        code = _keysym_to_code(e.keysym)
        if code:
            self.client.send_key(code, False)

    def _on_close(self) -> None:
        self._running = False
        self.client.close()
        self.root.destroy()

    # ------------------------------------------------------------------
    # Streaming loop
    # ------------------------------------------------------------------

    def _stream_loop(self) -> None:
        """Background thread: fetch JPEG snapshots and push to canvas."""
        while self._running:
            img = self.client.get_snapshot()
            if img:
                cw = max(1, self.canvas.winfo_width())
                ch = max(1, self.canvas.winfo_height())
                img = img.resize((cw, ch), Image.LANCZOS)
                photo = ImageTk.PhotoImage(img)
                original_size = img.size

                def _update(p=photo, sz=original_size) -> None:
                    self._photo = p           # keep reference — GC would delete it
                    if self._img_id is None:
                        self._img_id = self.canvas.create_image(0, 0, anchor=tk.NW, image=p)
                    else:
                        self.canvas.itemconfig(self._img_id, image=p)
                    self._status.set(f"{self.client.host}  ·  {sz[0]}×{sz[1]}")

                self.root.after(0, _update)
            else:
                self.root.after(0, lambda: self._status.set("Waiting for stream…"))

            time.sleep(0.05)   # ~20 FPS

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    def run(self) -> None:
        self._running = True
        threading.Thread(target=self._stream_loop, daemon=True).start()
        self.root.mainloop()


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(
        description="Connect to a GLKVM GL-RM10 KVM device and control it interactively.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python glkvm_client.py https://192.168.8.1 -u admin -p secret
  python glkvm_client.py https://glkvm.local  --width 1920 --height 1080

Once connected, the window captures all keyboard and mouse input and
forwards it to the remote machine in real time.
        """,
    )
    ap.add_argument("host", help="Device base URL, e.g. https://192.168.8.1")
    ap.add_argument("-u", "--user", default="admin", metavar="USERNAME",
                    help="KVMD username (default: admin)")
    ap.add_argument("-p", "--password", default="", metavar="PASSWORD",
                    help="KVMD password")
    ap.add_argument("--width", type=int, default=1280,
                    help="Initial window width in pixels (default: 1280)")
    ap.add_argument("--height", type=int, default=720,
                    help="Initial window height in pixels (default: 720)")
    args = ap.parse_args()

    client = GLKVMClient(args.host, args.user, args.password)

    print(f"Authenticating with {args.host} …")
    if not client.login():
        print("ERROR: Authentication failed. Verify your username and password.")
        return 1
    print("Authenticated successfully.")

    try:
        client.connect_ws()
        print("HID WebSocket connected — keyboard and mouse are active.")
    except Exception as exc:
        print(f"WARNING: WebSocket failed ({exc}).")
        print("         Continuing in view-only mode (no keyboard/mouse control).")

    GLKVMViewer(client, args.width, args.height).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
