"""Desktop entry point for offline note import and search."""

from __future__ import annotations

import sqlite3
import sys
import tkinter as tk
from contextlib import closing
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import __version__, library, manual
from .config import Config

SAMPLE = Path(__file__).resolve().parents[1] / "templates" / "sample-notes.jsonl"


def run() -> int:
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"无法打开桌面窗口：{exc}", file=sys.stderr)
        return 1

    root.title(f"小红书笔记归档 · {__version__}")
    root.geometry("850x650")
    root.minsize(580, 450)
    cfg = Config()
    query = tk.StringVar()
    status = tk.StringVar()
    ids = []

    frame = ttk.Frame(root, padding=20)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="小红书笔记归档", font=("TkDefaultFont", 22, "bold")).pack(anchor="w")
    ttk.Label(frame, text="从自己的本地档案里搜标题、正文和已有的 OCR 文字。").pack(anchor="w", pady=(4, 14))

    actions = ttk.Frame(frame)
    actions.pack(fill="x", pady=(0, 12))
    search = ttk.Frame(frame)
    search.pack(fill="x", pady=(0, 10))
    entry = ttk.Entry(search, textvariable=query)
    entry.pack(side="left", fill="x", expand=True)
    listing = tk.Listbox(frame, height=7, exportselection=False, activestyle="none")
    listing.pack(fill="x")
    detail_frame = ttk.Frame(frame)
    detail_frame.pack(fill="both", expand=True, pady=10)
    scroll = ttk.Scrollbar(detail_frame)
    scroll.pack(side="right", fill="y")
    body = tk.Text(detail_frame, wrap="word", height=9, padx=12, pady=12,
                   yscrollcommand=scroll.set, state="disabled")
    body.pack(side="left", fill="both", expand=True)
    scroll.configure(command=body.yview)
    ttk.Label(frame, textvariable=status, wraplength=540).pack(anchor="w")
    ttk.Label(frame, text=f"数据目录  {cfg.data_dir}", wraplength=540).pack(anchor="w", pady=(4, 0))

    def text(value: str) -> None:
        body.configure(state="normal")
        body.delete("1.0", "end")
        body.insert("1.0", value)
        body.configure(state="disabled")

    def show(_event=None) -> None:
        picked = listing.curselection()
        if not picked:
            return
        try:
            with closing(library.open_db(cfg.library_db, readonly=True)) as db:
                note = library.show(db, ids[picked[0]])
        except (OSError, sqlite3.Error) as exc:
            status.set(f"读取失败：{exc}")
            return
        if note:
            text("\n\n".join(str(note[k]) for k in ("raw_text", "ocr_text", "source_url") if note.get(k)))

    def refresh(_event=None) -> None:
        listing.delete(0, "end")
        text("")
        ids.clear()
        if not cfg.library_db.exists():
            status.set("档案库目前是空的。可以试用样例，或导入自己的笔记。")
            return
        keyword = query.get().strip()
        try:
            with closing(library.open_db(cfg.library_db, readonly=True)) as db:
                if keyword:
                    rows = library.search(db, keyword, limit=100)
                else:
                    rows = db.execute("SELECT note_id, title FROM notes ORDER BY capture_time DESC LIMIT 100").fetchall()
        except (OSError, sqlite3.Error) as exc:
            status.set(f"搜索失败：{exc}")
            return
        for note in rows:
            ids.append(note["note_id"])
            listing.insert("end", note["title"])
        status.set(f"显示 {len(ids)} 条（最多 100 条）" if ids else "没找到符合条件的笔记。")
        if ids:
            listing.selection_set(0)
            show()

    def import_notes(path: Path | None) -> None:
        try:
            notes = manual.read_notes(path) if path else []
            cfg.ensure()
            if path:
                added, skipped = manual.archive_notes(cfg.raw_dir, notes)
            else:
                added, skipped = 0, 0
            result = library.import_notes(cfg.raw_dir, cfg.library_db)
        except (ValueError, OSError, sqlite3.Error) as exc:
            messagebox.showerror("导入失败", str(exc), parent=root)
            return
        query.set("周末散步" if path == SAMPLE else "")
        refresh()
        status.set(f"库内共 {result['total']} 条" + (f" · 新增 {added} 条 · 跳过 {skipped} 条" if path else ""))

    def choose_file() -> None:
        path = filedialog.askopenfilename(parent=root, filetypes=[("JSONL", "*.jsonl"), ("所有文件", "*")])
        if path:
            import_notes(Path(path))

    ttk.Button(actions, text="试用样例", command=lambda: import_notes(SAMPLE)).pack(side="left", padx=(0, 6))
    ttk.Button(actions, text="导入 JSONL", command=choose_file).pack(side="left", padx=(0, 6))
    ttk.Button(actions, text="索引现有档案", command=lambda: import_notes(None)).pack(side="left")
    ttk.Button(search, text="搜索", command=refresh).pack(side="left", padx=(6, 0))
    entry.bind("<Return>", refresh)
    listing.bind("<<ListboxSelect>>", show)
    refresh()
    entry.focus_set()
    root.mainloop()
    return 0
