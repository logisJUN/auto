"""Windows desktop overlay widget: an always-on-top, draggable little window
showing how many positions are currently open on Bybit and each one's live
loss/profit % and USDT amount. Polls the dashboard's /api/positions JSON
endpoint (see dashboard/app.py) every REFRESH_MS -- it never talks to
Bybit directly, so it needs nothing beyond the same dashboard URL + token
already used to open the web dashboard in a browser.

The numbers themselves are already live on every poll -- dashboard.app's
_build_all_positions fetches a fresh price per position from Bybit on
every /api/positions call, nothing here or there caches a stale snapshot.
The only real "delay" is REFRESH_MS itself (how often this widget asks),
not data staleness. A persistent connection (a Bybit websocket feeding a
websocket endpoint on the dashboard) would shave that interval closer to
zero, but that's a materially bigger build (Bybit WS integration, plus a
websocket-capable layer in Flask/gunicorn on Render) for a difference a
human glancing at a small corner widget won't actually perceive -- polling
faster gets most of the practical benefit far more simply, bounded by how
much extra Bybit API traffic is worth it (this account has hit Bybit's
rate limit before from too many concurrent requests, see
render_app.py's module docstring) -- and, it turns out, by Render's own
egress bandwidth billing: polling with a fresh connection every time (no
Session reuse) made Render resend its full TLS certificate chain on every
single poll, which is outbound bytes from Render's side and a real
traced-to-this charge appeared because of it. Fixed by sharing one
requests.Session across every poll (HTTP keep-alive); REFRESH_MS can be
raised back up from here if even that reused-connection cost needs to be
lower.

This is a completely separate program from the trading bot/dashboard --
it's meant to be built into a single Windows .exe (see
.github/workflows/build-widget.yml, which builds it on a real Windows
runner via PyInstaller) and run on the user's own PC, not on Render. It
never places orders, closes positions, or writes anything back to the
bot -- strictly read-only, like opening the dashboard in a browser tab
that happens to stay pinned on top of every other window.

First run asks for the dashboard URL and token (e.g.
https://bybit-bot-uh6e.onrender.com and the DASHBOARD_TOKEN from .env) via
a small setup dialog, and remembers them in
%APPDATA%\\BybitPositionWidget\\config.json for next time. Right-click the
widget to reopen that dialog, force an immediate refresh, hide it, or
quit -- there's no title bar/close button by design (that's what makes it
look like a small always-visible counter instead of an ordinary window).

Hiding the widget (right-click -> 숨기기) only withdraws the window -- it
keeps running and polling in the background. Since a withdrawn,
overrideredirect window has no taskbar entry, the only way back is a
small system tray icon (bottom-right of the Windows taskbar) this also
creates, whose own right-click menu can show the widget again or quit for
real. Uses pystray, which picks the right native backend per OS at import
time -- this whole module only runs on Windows in practice (see
%APPDATA% below), and pystray's Windows backend is what actually gets
used; its API itself isn't Windows-specific.
"""
from __future__ import annotations

import json
import os
import threading
import tkinter as tk

import pystray
import requests
from PIL import Image, ImageDraw

REFRESH_MS = 2000
REQUEST_TIMEOUT_SEC = 8
WINDOW_WIDTH = 220


def _config_path() -> str:
    base = os.getenv("APPDATA") or os.path.expanduser("~")
    folder = os.path.join(base, "BybitPositionWidget")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "config.json")


def _load_config() -> dict:
    path = _config_path()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def _save_config(cfg: dict) -> None:
    try:
        with open(_config_path(), "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


def _split_url_and_token(url: str, token: str) -> tuple[str, str]:
    """Defensive against pasting the whole bookmarked dashboard link (URL +
    ?token=...) into the URL field alone instead of using the separate
    token field -- observed live, and it silently produces a URL that can
    never connect (the request ends up hitting .../?token=xxx/api/positions,
    not a real endpoint). If the URL has a query string, strip it off the
    URL; if the token field was left blank, pull a token= value out of
    that query string instead of just discarding it.
    """
    url = url.strip()
    if "?" in url:
        base, _, query = url.partition("?")
        if not token.strip():
            for part in query.split("&"):
                if part.startswith("token="):
                    token = part[len("token="):]
                    break
        url = base
    return url.rstrip("/"), token.strip()


class _SettingsDialog(tk.Toplevel):
    """A single window with both fields (URL + token) clearly labeled and
    separate -- replaces two back-to-back tkinter.simpledialog prompts,
    which (a) made it easy to paste the whole URL-with-token into the first
    one by mistake (see _split_url_and_token) and (b) could end up hidden
    BEHIND the main widget: simpledialog's dialog is a child of the main
    overlay window, which has -topmost set, and on Windows a topmost
    window doesn't reliably yield z-order to its own non-topmost children
    (observed live: reopening "설정..." to fix a bad URL/token appeared to
    do nothing, because the dialog was there but invisible underneath the
    overlay). This dialog sets its own -topmost + forces focus explicitly,
    independent of the parent's.
    """

    def __init__(self, parent: tk.Tk, cfg: dict, last_error: str | None):
        super().__init__(parent)
        self.result: tuple[str, str] | None = None
        self.title("Bybit 위젯 설정")
        self.configure(bg="#0d1117")
        self.resizable(False, False)
        self.transient(parent)

        tk.Label(self, text="대시보드 URL (예: https://bybit-bot-uh6e.onrender.com)",
                 fg="#8b949e", bg="#0d1117", anchor="w").pack(fill="x", padx=12, pady=(12, 2))
        self.url_entry = tk.Entry(self, width=42)
        self.url_entry.insert(0, cfg.get("url", ""))
        self.url_entry.pack(fill="x", padx=12)

        tk.Label(self, text="DASHBOARD_TOKEN", fg="#8b949e", bg="#0d1117",
                 anchor="w").pack(fill="x", padx=12, pady=(10, 2))
        self.token_entry = tk.Entry(self, width=42, show="*")
        self.token_entry.insert(0, cfg.get("token", ""))
        self.token_entry.pack(fill="x", padx=12)

        if last_error:
            tk.Label(self, text=f"마지막 연결 오류: {last_error}", fg="#ff7b72", bg="#0d1117",
                     wraplength=300, justify="left", anchor="w",
                     font=("Segoe UI", 8)).pack(fill="x", padx=12, pady=(10, 0))

        btn_row = tk.Frame(self, bg="#0d1117")
        btn_row.pack(fill="x", padx=12, pady=12)
        tk.Button(btn_row, text="저장", command=self._on_save, width=8).pack(side="right", padx=(6, 0))
        tk.Button(btn_row, text="취소", command=self._on_cancel, width=8).pack(side="right")

        self.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self.bind("<Return>", lambda _e: self._on_save())
        self.bind("<Escape>", lambda _e: self._on_cancel())

        self.attributes("-topmost", True)
        self.lift()
        self.after(50, self._force_focus)
        self.url_entry.focus_set()
        self.grab_set()
        self.wait_window(self)

    def _force_focus(self):
        self.lift()
        self.focus_force()

    def _on_save(self):
        url, token = _split_url_and_token(self.url_entry.get(), self.token_entry.get())
        self.result = (url, token)
        self.destroy()

    def _on_cancel(self):
        self.result = None
        self.destroy()


def _make_tray_icon_image() -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((2, 2, 62, 62), fill=(13, 17, 23, 255), outline=(126, 231, 135, 255), width=4)
    draw.text((22, 20), "B", fill=(126, 231, 135, 255))
    return img


class PositionWidget:
    def __init__(self):
        self.cfg = _load_config()
        self._last_error: str | None = None
        self.hidden = False
        # One shared connection, reused across every poll (requests.get()
        # at module level opens and tears down a brand new TLS connection
        # every single call -- at REFRESH_MS=2000, 24/7, that's tens of
        # thousands of fresh TLS handshakes a day, each one making the
        # server resend its full certificate chain as outbound bytes.
        # Reusing one Session keeps the connection alive via HTTP
        # keep-alive instead, cutting that overhead to effectively once.
        # Observed live: a real Render bandwidth overage charge traced back
        # to this.
        self._session = requests.Session()
        self.root = tk.Tk()
        self.root.withdraw()  # hidden until we know we have a URL/token

        if not self.cfg.get("url") or not self.cfg.get("token"):
            if not self._prompt_for_settings(first_run=True):
                self.root.destroy()
                raise SystemExit(0)

        self.root.withdraw()  # avoids a flash of a normal-decorated window before overrideredirect applies
        self.root.overrideredirect(True)  # no title bar/borders -- drag-to-move instead
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.92)
        except tk.TclError:
            pass  # not every platform supports per-window alpha -- harmless if missing
        self.root.configure(bg="#0d1117")

        x = self.cfg.get("x", 60)
        y = self.cfg.get("y", 60)
        self.root.geometry(f"{WINDOW_WIDTH}x90+{x}+{y}")

        self.frame = tk.Frame(self.root, bg="#0d1117", padx=10, pady=8)
        self.frame.pack(fill="both", expand=True)

        self.header_label = tk.Label(self.frame, text="연결 중...", fg="#8b949e", bg="#0d1117",
                                      font=("Segoe UI", 9), anchor="w")
        self.header_label.pack(fill="x")
        self.rows_frame = tk.Frame(self.frame, bg="#0d1117")
        self.rows_frame.pack(fill="x")

        self._drag_offset = (0, 0)
        for widget in (self.root, self.frame, self.header_label):
            widget.bind("<ButtonPress-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._do_drag)
            widget.bind("<ButtonRelease-1>", self._end_drag)
            widget.bind("<Button-3>", self._show_menu)

        self.root.deiconify()
        self._start_tray_icon()
        self._refresh()

    # -- system tray (the only way back once hidden) --------------------------------------------------------
    def _start_tray_icon(self):
        menu = pystray.Menu(
            pystray.MenuItem(lambda _item: ("위젯 보이기" if self.hidden else "위젯 숨기기"),
                              lambda: self._toggle_hidden()),
            pystray.MenuItem("설정...", lambda: self.root.after(0, lambda: self._prompt_for_settings(first_run=False))),
            pystray.MenuItem("종료", lambda: self._quit()),
        )
        self.tray_icon = pystray.Icon("bybit_position_widget", _make_tray_icon_image(),
                                       "Bybit Position Widget", menu)
        # pystray's run() blocks and owns its own native message loop -- runs in a
        # background thread so it doesn't fight tkinter's mainloop for the main
        # thread. Fine specifically because this is Windows-only in practice (see
        # module docstring); pystray's macOS backend requires the main thread,
        # which this would NOT satisfy there.
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def _toggle_hidden(self):
        self.hidden = not self.hidden
        self.root.after(0, self._apply_hidden_state)
        try:
            self.tray_icon.update_menu()
        except Exception:
            pass  # tray icon may not be ready yet/already stopping -- not worth failing the toggle over

    def _apply_hidden_state(self):
        try:
            if self.hidden:
                self.root.withdraw()
            else:
                self.root.deiconify()
                self.root.attributes("-topmost", True)  # re-assert -- some window managers drop it on withdraw/deiconify
        except tk.TclError:
            pass  # window may already be closing

    def _quit(self):
        try:
            self.tray_icon.stop()
        except Exception:
            pass
        try:
            self._session.close()
        except Exception:
            pass
        self.root.after(0, self.root.destroy)

    # -- dragging --------------------------------------------------------
    def _start_drag(self, event):
        self._drag_offset = (event.x, event.y)

    def _do_drag(self, event):
        x = self.root.winfo_pointerx() - self._drag_offset[0]
        y = self.root.winfo_pointery() - self._drag_offset[1]
        self.root.geometry(f"+{x}+{y}")

    def _end_drag(self, _event):
        self.cfg["x"] = self.root.winfo_x()
        self.cfg["y"] = self.root.winfo_y()
        _save_config(self.cfg)

    # -- right-click menu --------------------------------------------------------
    def _show_menu(self, event):
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="지금 새로고침", command=self._manual_refresh)
        menu.add_command(label="설정...", command=lambda: self._prompt_for_settings(first_run=False))
        menu.add_command(label="숨기기 (트레이 아이콘에서 다시 보이기)", command=self._toggle_hidden)
        menu.add_separator()
        menu.add_command(label="종료", command=self._quit)
        menu.tk_popup(event.x_root, event.y_root)

    def _prompt_for_settings(self, first_run: bool) -> bool:
        dialog = _SettingsDialog(self.root, self.cfg, self._last_error)
        if dialog.result is None:
            return not first_run and bool(self.cfg.get("url") and self.cfg.get("token"))
        self.cfg["url"], self.cfg["token"] = dialog.result
        _save_config(self.cfg)
        if not first_run:
            self._manual_refresh()
        return True

    # -- data refresh --------------------------------------------------------
    def _refresh(self):
        """The one and only recurring refresh loop -- started once from
        __init__. Never call this again elsewhere (a manual refresh or a
        settings change used to call this too, which re-armed a SECOND,
        independent recurring loop on top of the original one every time --
        each click/save added yet another permanent timer, all firing
        forever in parallel). Use _manual_refresh for a one-off fetch
        instead; the original loop here keeps running regardless.
        """
        self._manual_refresh()
        self.root.after(REFRESH_MS, self._refresh)

    def _manual_refresh(self):
        threading.Thread(target=self._fetch_and_update, daemon=True).start()

    def _fetch_and_update(self):
        url = self.cfg.get("url", "")
        token = self.cfg.get("token", "")
        try:
            resp = self._session.get(f"{url}/api/positions", params={"token": token},
                                      timeout=REQUEST_TIMEOUT_SEC)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            self._last_error = str(exc)
            self.root.after(0, self._render_error, str(exc))
            return
        self.root.after(0, self._render, data)

    def _render_error(self, message: str):
        try:
            self.header_label.config(text="⚠ 연결 실패", fg="#ff7b72")
        except tk.TclError:
            pass  # window may already be closing
        for child in self.rows_frame.winfo_children():
            child.destroy()
        self.root.geometry(f"{WINDOW_WIDTH}x50")

    def _render(self, data: dict):
        try:
            count = data.get("count", 0)
            positions = data.get("positions", [])
            self.header_label.config(text=f"포지션 {count}개", fg="#8b949e")
            for child in self.rows_frame.winfo_children():
                child.destroy()
            for p in positions:
                roi = p.get("roi_pct")
                pnl = p.get("unrealized")
                roi_str = f"{roi:+.2f}%" if roi is not None else "-"
                pnl_str = f"{pnl:+.2f} USDT" if pnl is not None else ""
                color = "#7ee787" if (roi is not None and roi >= 0) else "#ff7b72"
                block = tk.Frame(self.rows_frame, bg="#0d1117")
                block.pack(fill="x")
                top_row = tk.Frame(block, bg="#0d1117")
                top_row.pack(fill="x")
                tk.Label(top_row, text=p.get("symbol", ""), fg="#e6edf3", bg="#0d1117",
                         font=("Segoe UI", 10, "bold"), anchor="w").pack(side="left")
                tk.Label(top_row, text=roi_str, fg=color, bg="#0d1117",
                         font=("Segoe UI", 10, "bold"), anchor="e").pack(side="right")
                tk.Label(block, text=pnl_str, fg=color, bg="#0d1117",
                         font=("Segoe UI", 8), anchor="e").pack(fill="x")
                for w in (block, top_row):
                    w.bind("<ButtonPress-1>", self._start_drag)
                    w.bind("<B1-Motion>", self._do_drag)
                    w.bind("<ButtonRelease-1>", self._end_drag)
                    w.bind("<Button-3>", self._show_menu)
            height = 36 + max(1, len(positions)) * 36
            x, y = self.root.winfo_x(), self.root.winfo_y()
            self.root.geometry(f"{WINDOW_WIDTH}x{height}+{x}+{y}")
        except tk.TclError:
            pass  # window may already be closing

    def run(self):
        self.root.mainloop()


def main():
    try:
        widget = PositionWidget()
    except SystemExit:
        return
    widget.run()


if __name__ == "__main__":
    main()
