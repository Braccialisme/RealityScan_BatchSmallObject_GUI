"""
rc_batch_gui.py — RealityScan 2.0.1 Batch Photogrammetry Pipeline  (clean rebuild)
==================================================================================
Opéra Paris / Maquettes & Décors — 2026-02

Pick one MAQ folder (e.g. MAQ255_Wagner_LaWalkyrie). Every valid N* subfolder is
rebuilt into its own .fbx, unattended.

DESIGN GOAL of this rebuild: mirror the GUI's dead-simple "input → Start → export"
as closely as a headless command can. The old script piled on -mergeComponents,
-selectMaximalComponent and a cleanup chain that the GUI never runs, which fought
the component handling and produced doubled / island geometry. Those are gone.

What's left is the lean sequence:
    newScene → addFolder → align → setReconstructionRegionAuto
    → calculateNormalModel → [simplify] → unwrap → calculateTexture
    → exportSelectedModel → [exportSelectedComponentFile] → save → quit

ALIGNMENT QUALITY: -align takes NO arguments (passing a file = err:7182). Its
quality comes from RealityScan's GLOBAL alignment settings. To make headless
match the GUI, set your alignment settings once in the RC GUI's Alignment
Settings dialog — they persist and -align inherits them.

Dependencies:  Python 3.10+, standard library only.
Run:           py rc_batch_gui.py
"""
import json
import os
import queue
import shutil
import subprocess
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog

# =============================================================================
#  THEME
# =============================================================================
BG       = "#12131a"
PANEL    = "#1a1c26"
FIELD_BG = "#22243a"
TEXT     = "#cdd3f0"
DIM      = "#5a6080"
OK       = "#4be3a0"
WARN     = "#f0c060"
ERR      = "#f06060"
ACCENT   = "#5c6ef8"
ACCENT2  = "#a259e6"

FONT      = ("Consolas", 10)
FONT_B    = ("Consolas", 10, "bold")
FONT_SM   = ("Consolas", 9)
FONT_MONO = ("Consolas", 9)
FONT_H    = ("Consolas", 18, "bold")
FONT_SUB  = ("Consolas", 10)

IMAGE_EXTENSIONS = {".jpg", ".jpeg"}
IMAGES_SUBFOLDER = "JPG"

# =============================================================================
#  THEME HELPERS
# =============================================================================
def badge(parent, text):
    f = tk.Frame(parent, bg=ACCENT, padx=8, pady=3)
    tk.Label(f, text=text.upper(), font=FONT_B, bg=ACCENT, fg="white").pack()
    return f

def panel(parent):
    outer = tk.Frame(parent, bg=ACCENT2, padx=1, pady=1)
    inner = tk.Frame(outer, bg=PANEL, padx=14, pady=12)
    inner.pack(fill="both", expand=True)
    return outer, inner

def entry_widget(parent, var, width=None):
    kw = dict(textvariable=var, bg=FIELD_BG, fg=TEXT, font=FONT,
              relief="flat", insertbackground=TEXT, borderwidth=0,
              highlightthickness=1, highlightbackground=DIM, highlightcolor=ACCENT)
    if width:
        kw["width"] = width
    return tk.Entry(parent, **kw)

def button(parent, text, cmd):
    return tk.Button(parent, text=text, command=cmd, bg=FIELD_BG, fg=TEXT,
                     font=FONT_B, relief="flat", padx=12, pady=5,
                     activebackground=ACCENT, activeforeground="white",
                     borderwidth=0, cursor="hand2")

def primary_button(parent, text, cmd):
    return tk.Button(parent, text=text, command=cmd, bg=ACCENT, fg="white",
                     font=FONT_B, relief="flat", padx=16, pady=7,
                     activebackground="#7a8bff", activeforeground="white",
                     borderwidth=0, cursor="hand2")

def header(parent, title, subtitle):
    f = tk.Frame(parent, bg=BG)
    tk.Label(f, text=title, font=FONT_H, bg=BG, fg=TEXT).pack(anchor="w")
    tk.Label(f, text=subtitle, font=FONT_SUB, bg=BG, fg=DIM).pack(anchor="w")
    tk.Frame(f, bg=ACCENT, height=2).pack(fill="x", pady=(8, 0))
    return f

# =============================================================================
#  ENGINE — progress log
# =============================================================================
class ProgressLog:
    PENDING, PROCESSING, DONE, FAILED = "pending", "processing", "done", "failed"

    def __init__(self, log_path: Path):
        self.path = log_path
        self.data: dict = {}
        self._load()

    def _load(self):
        if self.path.exists():
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    self.data = json.load(f)
            except Exception:
                self.data = {}

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2, ensure_ascii=False)

    def _key(self, maq, n):       return f"{maq}/{n}"
    def get_status(self, maq, n): return self.data.get(self._key(maq, n), {}).get("status", self.PENDING)
    def is_done(self, maq, n):    return self.get_status(maq, n) == self.DONE

    def mark_processing(self, maq, n):
        self.data[self._key(maq, n)] = {"status": self.PROCESSING,
            "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "finished": None, "error": None}
        self._save()

    def mark_done(self, maq, n):
        k = self._key(maq, n); e = self.data.get(k, {})
        e.update({"status": self.DONE,
                  "finished": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "error": None})
        self.data[k] = e; self._save()

    def mark_failed(self, maq, n, error):
        k = self._key(maq, n); e = self.data.get(k, {})
        e.update({"status": self.FAILED,
                  "finished": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "error": error})
        self.data[k] = e; self._save()

    def summary(self):
        counts = {self.DONE: 0, self.FAILED: 0, self.PROCESSING: 0, self.PENDING: 0}
        for v in self.data.values():
            counts[v.get("status", self.PENDING)] += 1
        return counts

# =============================================================================
#  ENGINE — discovery
# =============================================================================
def sorted_images(jpg_folder: Path) -> list[Path]:
    return sorted([f for f in jpg_folder.iterdir()
                   if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS])

def image_count(jpg_folder: Path) -> int:
    return len(sorted_images(jpg_folder))

def discover_n_folders(maq_folder: Path) -> list[tuple[str, Path]]:
    """Sorted (n_name, jpg_folder) for every valid N* subfolder with images."""
    results = []
    if not maq_folder.exists():
        return results
    for n_dir in sorted(maq_folder.iterdir()):
        if not n_dir.is_dir() or n_dir.name.startswith("_"):
            continue
        if not n_dir.name.upper().startswith("N"):
            continue
        jpg_folder = n_dir / IMAGES_SUBFOLDER
        if jpg_folder.is_dir() and sorted_images(jpg_folder):
            results.append((n_dir.name, jpg_folder))
    return results

def prepare_input(src_folder: Path, prepped_root: Path,
                  skip_first: bool, gen_masks: bool,
                  thr_pct: float, open_px: int, close_px: int,
                  overwrite: bool, log_fn) -> Path:
    """
    Build the folder RC ingests. Originals are never touched.

    - skip_first: drop the first frame (beauty / colour-checker / ID shot).
    - gen_masks:  write a RealityScan mask layer so RC ignores the dark void in
                  BOTH alignment and reconstruction; original pixels stay for texture.
    - overwrite:  False reuses an existing prepped folder as-is (fast retry, no
                  re-copy / re-mask). True regenerates from scratch.

    Layout = RC PER-FILE layer convention in ONE flat folder (this is what
    headless -addFolder actually reads — the .mask SUBFOLDER layout is only
    picked up by the GUI's recursive import, which is why earlier masks were
    silently ignored and the floor still reconstructed):
        prepped_root/DSC_0001.jpg
        prepped_root/DSC_0001.jpg.mask.png   <- mask, matched by full name + .mask.png

    Mask convention: WHITE = keep (object), BLACK = ignore (void). If RC ends up
    reconstructing only the void, the convention is inverted and we flip it.

    Returns the folder to feed to -addFolder (prepped_root, or src if no-op).
    """
    if not skip_first and not gen_masks:
        return src_folder

    # Reuse path: don't touch an existing prepped folder.
    if not overwrite and prepped_root.exists():
        existing = sorted_images(prepped_root)
        if existing:
            log_fn(f"  ↳ reusing existing prepped folder ({len(existing)} images, no overwrite)\n", "dim")
            return prepped_root

    imgs = sorted_images(src_folder)
    if not imgs:
        raise RuntimeError("No images found")
    if skip_first:
        dropped, imgs = imgs[0].name, imgs[1:]
        if not imgs:
            raise RuntimeError("Only one image — nothing left after skip-first")
        log_fn(f"  ↳ skip-first: dropped {dropped}\n", "dim")

    prepped_root.mkdir(parents=True, exist_ok=True)
    for old in prepped_root.iterdir():        # clear stale geometry + masks
        if old.is_file():
            old.unlink()
    for f in imgs:                            # geometry copies (flat)
        shutil.copy2(f, prepped_root / f.name)

    if not gen_masks:
        log_fn(f"  ↳ prepped {len(imgs)} images (skip-first only)\n", "dim")
        return prepped_root

    try:
        from PIL import Image, ImageFilter
    except ImportError:
        raise RuntimeError("Mask generation needs Pillow — run: pip install pillow")

    thr = max(0, min(255, int(round(thr_pct / 100.0 * 255))))
    op, cl = max(0, int(open_px)), max(0, int(close_px))
    WORK = 1600  # mask working resolution (morphology on full 24MP is slow)

    for f in imgs:
        with Image.open(f) as im:
            im = im.convert("RGB"); W, H = im.size
            scale = min(1.0, WORK / max(W, H))
            wW, wH = max(1, int(W * scale)), max(1, int(H * scale))
            gray = im.convert("L").resize((wW, wH), Image.BILINEAR)
            mask = gray.point(lambda v, t=thr: 255 if v >= t else 0).convert("L")
            # opening (erode->dilate): removes white speckle / hairs in the void
            for _ in range(op): mask = mask.filter(ImageFilter.MinFilter(3))
            for _ in range(op): mask = mask.filter(ImageFilter.MaxFilter(3))
            # closing (dilate->erode): fills small holes inside the object
            for _ in range(cl): mask = mask.filter(ImageFilter.MaxFilter(3))
            for _ in range(cl): mask = mask.filter(ImageFilter.MinFilter(3))
            # PER-FILE name: <full image name>.mask.png  (e.g. DSC_0001.jpg.mask.png)
            mask.resize((W, H), Image.NEAREST).save(prepped_root / f"{f.name}.mask.png")

    log_fn(f"  ↳ prepped {len(imgs)} images + per-file masks "
           f"(thr={thr_pct}% open={op} close={cl})\n", "dim")
    return prepped_root

def clear_rc_temp(temp_path: Path, log_fn) -> None:
    """
    Delete the CONTENTS of temp_path (RC's scratch folder), leaving the folder
    itself. Guarded: refuses drive roots / very short paths and missing folders,
    so a mistyped path can't wipe real data. Locked files are skipped, not fatal.
    """
    if not temp_path or len(temp_path.parts) < 2:
        log_fn(f"  ⚠ Refusing to clear suspicious temp path: {temp_path}\n", "warn"); return
    if not temp_path.exists():
        log_fn(f"  ⚠ RC temp not found, skipping clear: {temp_path}\n", "warn"); return
    if not temp_path.is_dir():
        log_fn(f"  ⚠ RC temp is not a folder, skipping: {temp_path}\n", "warn"); return
    removed = 0
    for child in temp_path.iterdir():
        try:
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
            removed += 1
        except Exception:
            pass
    log_fn(f"  🧹 Cleared RC temp ({removed} items): {temp_path}\n", "dim")

# =============================================================================
#  ENGINE — command builder (lean, mirrors the GUI)
# =============================================================================
def build_command(rc_exe: str, jpg_folder: Path,
                  rsproj_path: Path, fbx_path: Path,
                  rsalign_path: Path | None,
                  unwrap_xml: str, export_xml: str,
                  simplify_tris: int) -> list[str]:
    """
    Lean headless pipeline meant to behave like GUI input → Start → export.

    -align takes NO arguments; alignment quality comes from RC's global settings
    (set them in the GUI's Alignment Settings dialog so headless inherits them).
    simplify_tris <= 0 skips -simplify (full-resolution mesh, like the GUI).
    """
    cmd = [
        rc_exe,
        "-headless",
        "-newScene",
        "-addFolder",            str(jpg_folder),
        "-align",                                  # zero args (err:7182 if given any)
        "-setReconstructionRegionAuto",
        "-calculateNormalModel",                   # creates + selects the model
        *(["-simplify", str(simplify_tris)] if simplify_tris and simplify_tris > 0 else []),
        "-unwrap",
        *([str(unwrap_xml)] if unwrap_xml else []),
        "-calculateTexture",
        "-exportSelectedModel",  str(fbx_path),
        *([str(export_xml)] if export_xml else []),
    ]
    if rsalign_path is not None:
        cmd += ["-exportSelectedComponentFile", str(rsalign_path)]
    cmd += ["-save", str(rsproj_path), "-quit"]
    return cmd

# =============================================================================
#  ENGINE — process control (streaming + killable)
# =============================================================================
def _kill_process_tree(proc: subprocess.Popen):
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            pass
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=10)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass

def run_streaming(cmd, timeout_sec, stop_event, log_fn):
    """
    Run cmd, stream combined stdout/stderr live. A watchdog enforces timeout and
    stop even when RC prints nothing (the silent-hang case).
    Returns (returncode, timed_out, stopped).
    """
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    state = {"timed_out": False, "stopped": False}
    finished = threading.Event()

    def watchdog():
        deadline = (time.time() + timeout_sec) if timeout_sec and timeout_sec > 0 else None
        while not finished.wait(0.5):
            if stop_event.is_set():
                state["stopped"] = True; _kill_process_tree(proc); return
            if deadline is not None and time.time() > deadline:
                state["timed_out"] = True; _kill_process_tree(proc); return

    wd = threading.Thread(target=watchdog, daemon=True); wd.start()
    try:
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                log_fn(f"    RS: {line}\n", "dim")
        rc = proc.wait()
    finally:
        finished.set(); wd.join(timeout=2)
    return rc, state["timed_out"], state["stopped"]

# =============================================================================
#  ENGINE — single object processor
# =============================================================================
def process_one(rc_exe, maq_name, n_name, jpg_folder, progress,
                rc_projects, deliverables, rc_components,
                unwrap_xml, export_xml, simplify_tris,
                timeout_sec, max_retries, stop_event,
                skip_first, gen_masks, mask_thr_pct, mask_open, mask_close,
                overwrite_prepped, log_fn) -> bool:
    label = f"{maq_name}/{n_name}"
    log_fn(f"{'─'*56}\n", "dim")
    log_fn(f"  START  {label}  ({image_count(jpg_folder)} images)\n", "accent")

    proj_dir  = rc_projects / maq_name / n_name
    deliv_dir = deliverables / maq_name / n_name
    proj_dir.mkdir(parents=True, exist_ok=True)
    deliv_dir.mkdir(parents=True, exist_ok=True)
    rsproj_path = proj_dir  / f"{maq_name}_{n_name}.rsproj"
    fbx_path    = deliv_dir / f"{maq_name}_{n_name}.fbx"

    rsalign_path = None
    if rc_components is not None:
        comp_dir = rc_components / maq_name / n_name
        comp_dir.mkdir(parents=True, exist_ok=True)
        rsalign_path = comp_dir / f"{maq_name}_{n_name}.rsalign"

    log_fn(f"  → Project:     {rsproj_path}\n", "dim")
    log_fn(f"  → Deliverable: {fbx_path}\n", "dim")

    try:
        feed_folder = prepare_input(
            jpg_folder, proj_dir / "_prepped_jpg",
            skip_first, gen_masks, mask_thr_pct, mask_open, mask_close,
            overwrite_prepped, log_fn)
    except Exception as e:
        err = f"Input prep failed: {e}"
        log_fn(f"  ✗ {err}\n", "err"); progress.mark_failed(maq_name, n_name, err)
        return False

    cmd = build_command(rc_exe, feed_folder, rsproj_path, fbx_path,
                        rsalign_path, unwrap_xml, export_xml, simplify_tris)
    log_fn(f"  CMD: {' '.join(str(c) for c in cmd)}\n", "dim")

    attempt = 0
    while attempt <= max_retries:
        if stop_event.is_set():
            log_fn(f"  ⏹ Stopped before {label}\n", "warn"); return False
        if attempt > 0:
            log_fn(f"  ↻ Retry {attempt}/{max_retries} — {label} (crash recovery)\n", "warn")

        progress.mark_processing(maq_name, n_name)
        t0 = time.time()
        try:
            returncode, timed_out, stopped = run_streaming(cmd, timeout_sec, stop_event, log_fn)
        except FileNotFoundError:
            err = f"Executable not found: {rc_exe}"
            log_fn(f"  ✗ {err}\n", "err"); progress.mark_failed(maq_name, n_name, err)
            return False
        except Exception as e:
            err = str(e); log_fn(f"  ✗ {err}\n", "err")
            attempt += 1
            if attempt <= max_retries: continue
            progress.mark_failed(maq_name, n_name, err); return False

        elapsed = time.time() - t0
        if stopped:
            log_fn(f"  ⏹ Killed {label} after {elapsed:.0f}s (stop requested)\n", "warn")
            return False
        if timed_out:
            err = (f"Timeout after {timeout_sec}s — killed. Usually a stalled or "
                   f"unrecognised command (open the object in the GUI to see).")
            log_fn(f"  ✗ {err}\n", "err"); progress.mark_failed(maq_name, n_name, err)
            return False
        if not fbx_path.exists():
            err = f"FBX not found after exit {returncode}: {fbx_path}"
            log_fn(f"  ✗ {err}\n", "err"); progress.mark_failed(maq_name, n_name, err)
            return False
        if returncode != 0:
            log_fn(f"  ⚠ Non-zero exit ({returncode}) but FBX found — marking done\n", "warn")

        progress.mark_done(maq_name, n_name)
        log_fn(f"  ✓ DONE  {label}  ({elapsed:.0f}s)\n", "ok")
        return True

    progress.mark_failed(maq_name, n_name, "Max retries exceeded")
    return False

# =============================================================================
#  GUI
# =============================================================================
class RCScanGUI(tk.Tk):
    DEFAULT_RC = r"E:\Programs\RealityScan_2.0\RealityScan.exe"

    def __init__(self):
        super().__init__()
        self.title("RC Batch — Opéra Paris")
        self.configure(bg=BG)
        self.geometry("1020x900")
        self.minsize(820, 480)          # can shrink small; whole UI scrolls
        self.q      = queue.Queue()
        self.worker = None
        self._stop  = threading.Event()
        self._build()
        self.after(60, self._drain)

    # ── Scrollable shell + layout ───────────────────────────────────────────
    def _build(self):
        # Whole UI lives inside a scrollable canvas so the log is reachable even
        # on a small (non-maximised) window.
        shell = tk.Frame(self, bg=BG); shell.pack(fill="both", expand=True)
        canvas = tk.Canvas(shell, bg=BG, highlightthickness=0)
        vbar = tk.Scrollbar(shell, orient="vertical", command=canvas.yview,
                            width=16, troughcolor=BG, bg=DIM,
                            activebackground=ACCENT, relief="flat",
                            borderwidth=0, highlightthickness=0)
        canvas.configure(yscrollcommand=vbar.set)
        vbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        root = tk.Frame(canvas, bg=BG, padx=18, pady=16)
        win = canvas.create_window((0, 0), window=root, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(win, width=e.width))
        root.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))

        # Mouse-wheel scrolls the whole UI (the log box overrides this when hovered).
        def _wheel(e):
            canvas.yview_scroll(int(-1 * (e.delta / 120)) or (-1 if e.delta > 0 else 1), "units")
        canvas.bind_all("<MouseWheel>", _wheel)
        canvas.bind_all("<Button-4>", lambda e: canvas.yview_scroll(-3, "units"))
        canvas.bind_all("<Button-5>", lambda e: canvas.yview_scroll(3, "units"))

        header(root, "RC BATCH",
               "Opéra Paris — Photogrammetry → FBX via RealityScan 2.0.1"
               ).pack(fill="x", pady=(0, 14))

        # RealityScan exe
        o, p = panel(root); o.pack(fill="x", pady=(0, 10))
        badge(p, "RealityScan").pack(anchor="w")
        row = tk.Frame(p, bg=PANEL); row.pack(fill="x", pady=(10, 0))
        self.rc_var = tk.StringVar(value=self.DEFAULT_RC)
        entry_widget(row, self.rc_var).pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
        button(row, "Browse", self._browse_rc).pack(side="right")

        # Input MAQ
        o, p = panel(root); o.pack(fill="x", pady=(0, 10))
        badge(p, "Input").pack(anchor="w")
        row = tk.Frame(p, bg=PANEL); row.pack(fill="x", pady=(10, 0))
        tk.Label(row, text="MAQ folder", font=FONT_B, bg=PANEL, fg=TEXT,
                 width=16, anchor="w").pack(side="left")
        self.maq_var = tk.StringVar()
        entry_widget(row, self.maq_var).pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
        button(row, "Browse", self._browse_maq).pack(side="right")

        # Output roots
        o, p = panel(root); o.pack(fill="x", pady=(0, 10))
        badge(p, "Output roots").pack(anchor="w")
        self.proj_var  = tk.StringVar()
        self.deliv_var = tk.StringVar()
        self.comp_var  = tk.StringVar()
        for label_txt, var, cmd_fn in [
            ("RC_Projects root",  self.proj_var,  self._browse_proj),
            ("Deliverables root", self.deliv_var, self._browse_deliv),
            ("RC_Components root\n(rsalign, optional)", self.comp_var, self._browse_comp),
        ]:
            row = tk.Frame(p, bg=PANEL); row.pack(fill="x", pady=(8, 0))
            tk.Label(row, text=label_txt, font=FONT_B, bg=PANEL, fg=TEXT,
                     width=24, anchor="w", justify="left").pack(side="left")
            entry_widget(row, var).pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
            button(row, "Browse", cmd_fn).pack(side="right")

        # XML settings (unwrap / export only — alignment is global, not a file)
        o, p = panel(root); o.pack(fill="x", pady=(0, 10))
        badge(p, "XML Settings").pack(anchor="w")
        self.unwrap_var = tk.StringVar(value="")
        self.export_var = tk.StringVar(value="")
        for label_txt, var, cmd_fn in [
            ("Unwrap XML", self.unwrap_var, self._browse_unwrap),
            ("Export XML", self.export_var, self._browse_export),
        ]:
            row = tk.Frame(p, bg=PANEL); row.pack(fill="x", pady=(8, 0))
            tk.Label(row, text=label_txt, font=FONT_B, bg=PANEL, fg=TEXT,
                     width=16, anchor="w").pack(side="left")
            entry_widget(row, var).pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
            button(row, "Browse", cmd_fn).pack(side="right")
        tk.Label(p, text="Alignment settings are global — set them in the RC GUI's "
                 "Alignment Settings dialog so headless -align inherits them.",
                 font=FONT_SM, bg=PANEL, fg=DIM, justify="left",
                 wraplength=640).pack(anchor="w", pady=(8, 0))

        # Options
        o, p = panel(root); o.pack(fill="x", pady=(0, 10))
        badge(p, "Options").pack(anchor="w")
        opt = tk.Frame(p, bg=PANEL); opt.pack(fill="x", pady=(12, 0))
        self.tris_var    = tk.StringVar(value="0")
        self.timeout_var = tk.StringVar(value="1800")
        self.retry_var   = tk.StringVar(value="1")
        self.skipfirst_var = tk.BooleanVar(value=True)
        self.rsalign_var = tk.BooleanVar(value=False)
        self.force_var   = tk.BooleanVar(value=False)
        self.cleartemp_var = tk.BooleanVar(value=True)
        self.temp_var    = tk.StringVar(value=r"E:\RealityScan.Temp")
        self._opt_field(opt, "Simplify triangles", self.tris_var,    0, "0 = full mesh (like the GUI). >0 = target tri count.")
        self._opt_field(opt, "Timeout (seconds)",  self.timeout_var, 1, "Per-object kill timeout. Set LOW (e.g. 300) while testing.")
        self._opt_field(opt, "Max retries",        self.retry_var,   2, "Crash retries only — timeouts never retry.")
        chk = tk.Frame(opt, bg=PANEL); chk.grid(row=3, column=0, columnspan=3, sticky="w", pady=(10, 0))
        for var, text in [
            (self.skipfirst_var, "Skip first shot (beauty / colour-checker / ID)"),
            (self.rsalign_var,   "Export .rsalign to RC_Components"),
            (self.force_var,     "Force — reprocess objects already marked done"),
            (self.cleartemp_var, "Clear RC temp before batch"),
        ]:
            tk.Checkbutton(chk, variable=var, text=text, font=FONT, bg=PANEL, fg=TEXT,
                           selectcolor=FIELD_BG, activebackground=PANEL,
                           activeforeground=TEXT, highlightthickness=0,
                           borderwidth=0, anchor="w").pack(side="left", padx=(0, 20))
        trow = tk.Frame(opt, bg=PANEL); trow.grid(row=4, column=0, columnspan=3, sticky="we", pady=(10, 0))
        tk.Label(trow, text="RC temp", font=FONT_B, bg=PANEL, fg=TEXT,
                 width=16, anchor="w").pack(side="left")
        entry_widget(trow, self.temp_var).pack(side="left", fill="x", expand=True, ipady=6, padx=(0, 8))
        button(trow, "Browse", self._browse_temp).pack(side="right")

        # Background mask (RC .mask layer, generated with Pillow)
        o, p = panel(root); o.pack(fill="x", pady=(0, 10))
        badge(p, "Background mask").pack(anchor="w")
        self.genmask_var   = tk.BooleanVar(value=True)
        self.overwrite_var = tk.BooleanVar(value=True)
        mk_chk = tk.Frame(p, bg=PANEL); mk_chk.pack(fill="x", pady=(10, 0))
        tk.Checkbutton(mk_chk, variable=self.genmask_var,
                       text="Generate masks (RC ignores the dark void)",
                       font=FONT, bg=PANEL, fg=TEXT, selectcolor=FIELD_BG,
                       activebackground=PANEL, activeforeground=TEXT,
                       highlightthickness=0, borderwidth=0, anchor="w").pack(side="left", padx=(0, 20))
        tk.Checkbutton(mk_chk, variable=self.overwrite_var,
                       text="Overwrite prepped (off = reuse existing, fast retry)",
                       font=FONT, bg=PANEL, fg=TEXT, selectcolor=FIELD_BG,
                       activebackground=PANEL, activeforeground=TEXT,
                       highlightthickness=0, borderwidth=0, anchor="w").pack(side="left")
        mko = tk.Frame(p, bg=PANEL); mko.pack(fill="x", pady=(10, 0))
        self.maskthr_var   = tk.StringVar(value="5")
        self.maskopen_var  = tk.StringVar(value="4")
        self.maskclose_var = tk.StringVar(value="2")
        self._opt_field(mko, "Threshold (% black)", self.maskthr_var,   0, "Pixels darker than this %% become void. ~5%% for a black backdrop.")
        self._opt_field(mko, "Open / despeckle (px)", self.maskopen_var, 1, "Erode->dilate: eats bright speckle & hairs in the void.")
        self._opt_field(mko, "Close / fill (px)",     self.maskclose_var, 2, "Dilate->erode: fills small holes inside the object.")
        tk.Label(p, text="Needs Pillow:  pip install pillow   ·   WHITE=keep, BLACK=ignore "
                 "(flip if RC reconstructs only the void)",
                 font=FONT_SM, bg=PANEL, fg=DIM, justify="left", wraplength=640
                 ).pack(anchor="w", pady=(8, 0))

        # Progress
        o, p = panel(root); o.pack(fill="x", pady=(0, 10))
        badge(p, "Progress").pack(anchor="w")
        pf = tk.Frame(p, bg=PANEL); pf.pack(fill="x", pady=(10, 0))
        self.progress_label = tk.Label(pf, text="Idle", font=FONT_SM, bg=PANEL, fg=DIM, anchor="w")
        self.progress_label.pack(fill="x")
        bar_bg = tk.Frame(pf, bg=FIELD_BG, height=8); bar_bg.pack(fill="x", pady=(6, 0))
        self.bar_fill = tk.Frame(bar_bg, bg=ACCENT, height=8)
        self.bar_fill.place(x=0, y=0, relheight=1.0, relwidth=0.0)
        self._bar_bg = bar_bg

        # Actions
        act = tk.Frame(root, bg=BG); act.pack(fill="x", pady=(0, 10))
        self.run_btn = primary_button(act, "▶  Run", self._run); self.run_btn.pack(side="left")
        button(act, "⏹  Stop",         self._stop_run).pack(side="left", padx=(8, 0))
        button(act, "🔬 Test 1 object", self._test_one).pack(side="left", padx=(8, 0))
        button(act, "Scan",            self._scan).pack(side="left", padx=(8, 0))
        button(act, "Clear log",       self._clear_log).pack(side="left", padx=(8, 0))

        # Log
        o, p = panel(root); o.pack(fill="both", expand=True)
        badge(p, "Output").pack(anchor="w")
        wrap = tk.Frame(p, bg=PANEL); wrap.pack(fill="both", expand=True, pady=(10, 0))
        self.out = tk.Text(wrap, bg=FIELD_BG, fg=TEXT, font=FONT_MONO, relief="flat",
                           wrap="word", borderwidth=0, padx=10, pady=8, height=16)
        sb = tk.Scrollbar(wrap, command=self.out.yview, width=16, troughcolor=BG,
                          bg=DIM, activebackground=ACCENT, relief="flat",
                          borderwidth=0, highlightthickness=0)
        self.out.config(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y"); self.out.pack(side="left", fill="both", expand=True)

        def _log_wheel(e):
            self.out.yview_scroll(int(-1 * (e.delta / 120)) or (-1 if e.delta > 0 else 1), "units")
            return "break"   # don't also scroll the whole page
        self.out.bind("<MouseWheel>", _log_wheel)
        self.out.bind("<Button-4>", lambda e: (self.out.yview_scroll(-3, "units"), "break")[1])
        self.out.bind("<Button-5>", lambda e: (self.out.yview_scroll(3, "units"), "break")[1])

        for tag, col in (("ok", OK), ("warn", WARN), ("err", ERR), ("dim", DIM), ("accent", ACCENT)):
            self.out.tag_config(tag, foreground=col)
        self._log("RC Batch ready. Lean GUI-style pipeline. Set paths and Run.\n", "dim")

    def _opt_field(self, parent, label, var, row, hint=""):
        tk.Label(parent, text=label, font=FONT_B, bg=PANEL, fg=TEXT
                 ).grid(row=row, column=0, sticky="w", pady=4)
        e = entry_widget(parent, var); e.config(width=12)
        e.grid(row=row, column=1, sticky="w", padx=(14, 0), ipady=3)
        if hint:
            tk.Label(parent, text=hint, font=FONT_SM, bg=PANEL, fg=DIM
                     ).grid(row=row, column=2, sticky="w", padx=(14, 0))

    # ── Browse helpers ────────────────────────────────────────────────────────
    def _browse_rc(self):
        p = filedialog.askopenfilename(title="Select RealityScan.exe",
                                       filetypes=[("Executable", "*.exe"), ("All", "*.*")])
        if p: self.rc_var.set(p)

    def _browse_maq(self):
        p = filedialog.askdirectory(title="Select MAQ folder")
        if p:
            self.maq_var.set(p); self._autofill_outputs(Path(p))

    def _autofill_outputs(self, maq_path: Path):
        try:
            q = maq_path
            for _ in range(8):
                q = q.parent
                phot = q / "02_Photogrammetry"
                if phot.is_dir():
                    if not self.proj_var.get():  self.proj_var.set(str(phot / "RC_Projects"))
                    if not self.deliv_var.get(): self.deliv_var.set(str(phot / "Deliverables"))
                    if not self.comp_var.get():  self.comp_var.set(str(phot / "RC_Components"))
                    self._log(f"Auto-filled output roots from {phot}\n", "dim")
                    return
        except Exception:
            pass

    def _browse_proj(self):
        p = filedialog.askdirectory(title="Select RC_Projects root")
        if p: self.proj_var.set(p)

    def _browse_deliv(self):
        p = filedialog.askdirectory(title="Select Deliverables root")
        if p: self.deliv_var.set(p)

    def _browse_comp(self):
        p = filedialog.askdirectory(title="Select RC_Components root")
        if p: self.comp_var.set(p)

    def _browse_temp(self):
        p = filedialog.askdirectory(title="Select RealityScan temp folder")
        if p: self.temp_var.set(p)

    def _browse_unwrap(self):
        p = filedialog.askopenfilename(title="Select unwrap .xml",
                                       filetypes=[("XML", "*.xml"), ("All", "*.*")])
        if p: self.unwrap_var.set(p)

    def _browse_export(self):
        p = filedialog.askopenfilename(title="Select export .xml",
                                       filetypes=[("XML", "*.xml"), ("All", "*.*")])
        if p: self.export_var.set(p)

    # ── Validation / progress file ──────────────────────────────────────────
    def _validate(self) -> bool:
        rc_exe = self.rc_var.get().strip()
        maq    = self.maq_var.get().strip()
        if not Path(rc_exe).exists():
            self._log(f"✗ RealityScan.exe not found: {rc_exe}\n", "err"); return False
        if not maq or not Path(maq).is_dir():
            self._log("✗ MAQ folder not found or not set.\n", "err"); return False
        if not self.proj_var.get().strip():
            self._log("✗ RC_Projects root not set.\n", "err"); return False
        if not self.deliv_var.get().strip():
            self._log("✗ Deliverables root not set.\n", "err"); return False
        for lbl, var in [("Unwrap XML", self.unwrap_var), ("Export XML", self.export_var)]:
            v = var.get().strip()
            if v and not Path(v).exists():
                self._log(f"✗ {lbl} set but not found: {v}\n", "err"); return False
        return True

    def _get_progress(self) -> ProgressLog:
        try:
            base = Path(__file__).resolve().parent
        except NameError:
            base = Path.cwd()
        return ProgressLog(base / "rc_progress.json")

    # ── Scan ──────────────────────────────────────────────────────────────────
    def _scan(self):
        maq = self.maq_var.get().strip()
        if not maq or not Path(maq).is_dir():
            self._log("Pick a valid MAQ folder first.\n", "warn"); return
        maq_path = Path(maq); maq_name = maq_path.name
        objects = discover_n_folders(maq_path); progress = self._get_progress()
        self._log(f"\nScan: {maq_name}\n", "ok")
        self._log(f"  Found {len(objects)} valid N* folder(s):\n", "dim")
        for n_name, jpg_folder in objects:
            self._log(f"  [{progress.get_status(maq_name, n_name):10s}]  "
                      f"{n_name}  ({image_count(jpg_folder)} images)\n", "dim")
        self._log("\n")

    # ── Log helpers ───────────────────────────────────────────────────────────
    def _log(self, text, tag=None):
        self.out.insert("end", text, (tag,) if tag else ()); self.out.see("end")

    def _clear_log(self):
        self.out.delete("1.0", "end")

    def _set_progress(self, current, total, label=""):
        pct = current / total if total else 0
        self._bar_bg.update_idletasks(); self.bar_fill.place(relwidth=pct)
        self.progress_label.config(text=label or f"{current} / {total}  ({pct*100:.1f}%)", fg=TEXT)

    # ── Stop ──────────────────────────────────────────────────────────────────
    def _stop_run(self):
        if not (self.worker and self.worker.is_alive()):
            self._log("Nothing running.\n", "dim"); return
        self._stop.set()
        self._log("⏹ Stop requested — killing the running RealityScan now.\n", "warn")

    # ── Test 1 / Run ────────────────────────────────────────────────────────
    def _test_one(self):
        if not self._validate(): return
        maq_path = Path(self.maq_var.get().strip())
        objects = discover_n_folders(maq_path)
        if not objects:
            self._log("No valid N* folders found.\n", "warn"); return
        n_name, jpg_folder = objects[0]
        self._log(f"\n🔬 Test run: {maq_path.name}/{n_name}\n", "accent")
        self._start_worker([(n_name, jpg_folder)], maq_path.name, force_override=True)

    def _run(self):
        if self.worker and self.worker.is_alive():
            self._log("Already running…\n", "warn"); return
        if not self._validate(): return
        maq_path = Path(self.maq_var.get().strip())
        objects = discover_n_folders(maq_path)
        if not objects:
            self._log("No valid N* folders found.\n", "warn"); return
        self._log(f"\n▶  MAQ  : {maq_path}\n▶  Objects: {len(objects)}\n\n", "ok")
        self._start_worker(objects, maq_path.name)

    def _start_worker(self, objects, maq_name, force_override=False):
        self._stop.clear()
        self.run_btn.config(state="disabled", text="Running…")

        rc_exe     = self.rc_var.get().strip()
        proj_root  = Path(self.proj_var.get().strip())
        deliv_root = Path(self.deliv_var.get().strip())
        rsalign    = self.rsalign_var.get()
        comp_root  = (Path(self.comp_var.get().strip())
                      if (rsalign and self.comp_var.get().strip()) else None)

        def _norm(s):
            s = s.strip(); return str(Path(s)) if s else ""
        unwrap_xml = _norm(self.unwrap_var.get())
        export_xml = _norm(self.export_var.get())
        force      = self.force_var.get() or force_override
        skip_first = self.skipfirst_var.get()
        gen_masks  = self.genmask_var.get()
        overwrite_prepped = self.overwrite_var.get()
        clear_temp = self.cleartemp_var.get()
        temp_path  = Path(self.temp_var.get().strip()) if self.temp_var.get().strip() else None

        try:
            simplify_tris = int(self.tris_var.get().strip())
            timeout_sec   = int(self.timeout_var.get().strip())
            max_retries   = int(self.retry_var.get().strip())
            mask_thr_pct  = float(self.maskthr_var.get().strip())
            mask_open     = int(self.maskopen_var.get().strip())
            mask_close    = int(self.maskclose_var.get().strip())
        except ValueError:
            self._log("✗ Invalid number in Simplify / Timeout / Retries / Mask fields.\n", "err")
            self.run_btn.config(state="normal", text="▶  Run"); return

        progress = self._get_progress(); stop_event = self._stop; q = self.q

        def job():
            total = len(objects); done_c = failed_c = skipped_c = 0
            q.put(("__total__", total))
            if clear_temp and temp_path is not None:
                clear_rc_temp(temp_path, lambda m, t=None: q.put((m, t)))
            for i, (n_name, jpg_folder) in enumerate(objects):
                if stop_event.is_set():
                    q.put(("__progress__", i, total, f"Stopped at {i}/{total}")); break

                fbx_path = deliv_root / maq_name / n_name / f"{maq_name}_{n_name}.fbx"
                # Skip only if marked done AND the FBX still exists (deleting the
                # output un-skips it automatically).
                if not force and progress.is_done(maq_name, n_name) and fbx_path.exists():
                    q.put((f"  skip  {maq_name}/{n_name}  (already done)\n", "dim"))
                    skipped_c += 1
                    q.put(("__progress__", i + 1, total,
                           f"{i+1}/{total}  skip={skipped_c}  ✓={done_c}  ✗={failed_c}"))
                    continue

                def log_fn(msg, tag=None, _q=q): _q.put((msg, tag))

                ok = process_one(
                    rc_exe, maq_name, n_name, jpg_folder, progress,
                    proj_root, deliv_root, comp_root,
                    unwrap_xml, export_xml, simplify_tris,
                    timeout_sec, max_retries, stop_event,
                    skip_first, gen_masks, mask_thr_pct, mask_open, mask_close,
                    overwrite_prepped, log_fn)
                if ok: done_c += 1
                else:  failed_c += 1
                q.put(("__progress__", i + 1, total,
                       f"{i+1}/{total}  ✓={done_c}  ✗={failed_c}  skip={skipped_c}"))

            totals = progress.summary()
            q.put((f"\n{'═'*56}\n", None))
            q.put(("  BATCH COMPLETE\n", None))
            q.put((f"  ✓ done={done_c}  ✗ failed={failed_c}  ↷ skipped={skipped_c}\n", None))
            q.put((f"  Overall log: {totals}\n", None))
            if failed_c:
                q.put(("  ⚠ Re-run to retry failed objects.\n", "warn"))
            q.put(("__done__", failed_c == 0))

        self.worker = threading.Thread(target=job, daemon=True); self.worker.start()

    # ── Queue drain ───────────────────────────────────────────────────────────
    def _drain(self):
        try:
            while True:
                item = self.q.get_nowait()
                if isinstance(item, tuple):
                    if item[0] == "__done__":
                        self.run_btn.config(state="normal", text="▶  Run")
                        self._log("✓ All done.\n" if item[1] else "⚠ Finished with errors.\n",
                                  "ok" if item[1] else "warn")
                    elif item[0] == "__progress__":
                        _, cur, tot, label = item; self._set_progress(cur, tot, label)
                    elif item[0] == "__total__":
                        self._set_progress(0, item[1], f"0 / {item[1]}")
                    else:
                        msg, tag = item; self._log(msg, tag)
                else:
                    self._log(item, None)
        except queue.Empty:
            pass
        self.after(60, self._drain)

# =============================================================================
#  ENTRY POINT
# =============================================================================
if __name__ == "__main__":
    RCScanGUI().mainloop()