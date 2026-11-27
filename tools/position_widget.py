"""Windows desktop overlay widget: an always-on-top, draggable little window
showing how many positions are currently open on Bybit and each one's live
loss/profit % and USDT amount. Polls the dashboard's /api/positions JSON
endpoint (see
dashboard/app.py) every few seconds -- it never talks to Bybit directly,
so it needs nothing beyond the same dashboard URL + token already used to
open the web dashboard in a browser.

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
widget to reopen that dialog, force an immediate refresh, or quit --
there's no title bar/close button by design (that's what makes it look
like a small always-visible counter instead of an ordinary window).
"""
from __future__ import annotations

import json
import os
import threading
import tkinter as tk
from tkinter import messagebox, simpledialog

import requests

REFRESH_MS = 5000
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


class PositionWidget:
    def __init__(self):
        self.cfg = _load_config()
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
        self._refresh()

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
        menu.add_command(label="지금 새로고침", command=self._refresh)
        menu.add_command(label="설정...", command=lambda: self._prompt_for_settings(first_run=False))
        menu.add_separator()
        menu.add_command(label="종료", command=self.root.destroy)
        menu.tk_popup(event.x_root, event.y_root)

    def _prompt_for_settings(self, first_run: bool) -> bool:
        # root stays withdrawn (hidden) here on purpose -- simpledialog works
        # fine with a withdrawn parent, and deiconifying it would otherwise
        # flash an empty, default-sized "tk"-titled window behind the dialog
        # (observed live) for no reason.
        url = simpledialog.askstring(
            "대시보드 주소", "대시보드 URL (예: https://bybit-bot-uh6e.onrender.com)",
            initialvalue=self.cfg.get("url", ""), parent=self.root)
        if url is None:
            return not first_run and bool(self.cfg.get("url") and self.cfg.get("token"))
        token = simpledialog.askstring(
            "대시보드 토큰", "DASHBOARD_TOKEN 값", initialvalue=self.cfg.get("token", ""), parent=self.root)
        if token is None:
            return not first_run and bool(self.cfg.get("url") and self.cfg.get("token"))
        self.cfg["url"] = url.strip().rstrip("/")
        self.cfg["token"] = token.strip()
        _save_config(self.cfg)
        if not first_run:
            self._refresh()
        return True

    # -- data refresh --------------------------------------------------------
    def _refresh(self):
        threading.Thread(target=self._fetch_and_update, daemon=True).start()
        self.root.after(REFRESH_MS, self._refresh)

    def _fetch_and_update(self):
        url = self.cfg.get("url", "")
        token = self.cfg.get("token", "")
        try:
            resp = requests.get(f"{url}/api/positions", params={"token": token},
                                 timeout=REQUEST_TIMEOUT_SEC)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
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
