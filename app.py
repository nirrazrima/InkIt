#!/usr/bin/env python3
"""
=============================================================================
InkIt — Frame-Accurate Video Player with Pressure-Sensitive Drawing
=============================================================================

ARCHITECTURE & COMPONENT MAP:
-----------------------------------------------------------------------------
1. SYSTEM & DEPENDENCIES CONFIGURATION
   - Core libraries: PySide6 (Qt6), OpenCV (cv2), NumPy
   - get_ffmpeg_path(): Resolves FFmpeg binary across PyInstaller frozen bundles,
     imageio_ffmpeg, local directory, PATH, and system installations.

2. DATA MODELS & SERIALIZATION
   - Point: Sub-pixel coordinate (x, y) with stylus pressure (0.0 to 1.0)
   - Stroke: Collection of points with color, base width, opacity, eraser flag
   - Project: Video metadata, frame count, FPS, per-frame stroke map, JSON I/O

3. VIDEO DECODING & HELPERS
   - VideoReader: frame-accurate OpenCV reader (timestamp-verified seeks + LRU frame cache)
   - bgr_to_qimage(): Fast color conversion from OpenCV BGR to Qt QImage
   - config_dir(): Roaming application data directory (%APPDATA%/InkIt)
   - DEFAULT_SHORTCUTS & ACTION_LABELS: Global keyboard shortcut maps

4. CUSTOM UI WIDGETS & DIALOGS
   - TimelineSlider: Custom scrub bar with yellow dots for annotated frames
   - ShortcutDialog: Interactive table for customizing keyboard shortcuts
   - SettingsDialog: Dialog to configure autosave folder & clean up backups
   - ClickableLabel: Hand-cursor label for toggling frame/time display

5. VECTOR ICONS & GRAPHICS HELPERS
   - make_nav_icon(): Procedural vector navigation arrows (prev/next/drawings)
   - make_tool_icon(): Procedural vector tool icons (eye, trash, loop, audio)
   - app_icon_path(): Resolves icon.ico/icon.png across frozen and source modes
   - write_default_icon(): Procedural icon generator fallback

6. TIME & AUTOSAVE UTILITIES
   - default_settings(): App defaults (colors, opacities, paths, history)
   - default_autosave_dir(): Default autosave location (%USERPROFILE%/Documents/InkIt/Autosave)
   - is_autosave_name(): Identifies autosaved backup filenames
   - format_time(): Converts frame number to timecode string

7. DRAWING CANVAS (Canvas Widget)
   - Coordinate transformation: Normalizes screen points (0.0 to 1.0)
   - Pressure-sensitive brush engine with antialiased geometric interpolation
   - Isolated layer opacity compositing (prevents stamp overlapping artifacts)
   - Mouse & Wacom Stylus tablet event handlers (pressure, eraser tip, barrel buttons)
   - Middle-click mouse scrubbing & scroll wheel stepping

8. VIDEO EXPORT ENGINE
   - render_annotations_on_bgr(): High-quality alpha compositing onto video frames
   - ExportWorker: Background QThread encoding MP4/MOV with FFmpeg subprocess

9. MAIN APPLICATION WINDOW (MainWindow)
   - UI Construction (_build_ui):
       * Toolbar Controls (Pen, Eraser, Color Picker, 4 Fixed Color Circles)
       * Size Slider (1 to 80 px)
       * Pen Opacity Slider (0% to 100%)
       * Clip Opacity Slider (0% to 100%)
       * Notes Opacity Slider (0% to 100%)
       * Hide Notes Button & Clear Frame Button
       * Playback Controls (Play/Pause, Prev/Next Frame, Prev/Next Drawing)
       * Loop Toggle & Audio Toggle (with right-click export audio context menu)
       * Timeline Slider Scrubber & Timecode / Frame Display
   - Menus, Shortcuts, Video / Scene loading, Settings persistence, Audio sync

10. SYSTEM INTEGRATION & ENTRY POINT
   - register_inkit_association(): Windows Registry .inkit file association
   - main(): QApplication startup, arguments parser, window presentation
=============================================================================
"""

from __future__ import annotations

import base64
import csv
import ctypes
import html
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

# Packaged (Nuitka) bootstrap: point Qt at plugins bundled next to the exe.
# Dev runs never hit this — "__compiled__" only exists under Nuitka.
if "__compiled__" in globals():
    _base = os.path.dirname(os.path.abspath(__file__))
    _qplug = os.path.join(_base, "QtPlugins")
    if os.path.isdir(_qplug):
        os.environ["QT_PLUGIN_PATH"] = _qplug
        try:
            os.add_dll_directory(_qplug)
        except OSError:
            pass

try:
    from version import __version__, display_version, title_base
except ImportError:  # running app.py without version.py next to it
    __version__ = "0.0.0"

    def display_version() -> str:
        return __version__

    def title_base() -> str:
        return f"InkIt {__version__}"

# OpenEXR decoding in OpenCV 4.x is opt-in and must be enabled before import.
os.environ.setdefault("OPENCV_IO_ENABLE_OPENEXR", "1")

import cv2
import numpy as np
from PySide6.QtCore import (
    QByteArray,
    QEvent,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QThread,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QCursor,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QGuiApplication,
    QIcon,
    QImage,
    QIntValidator,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QPointingDevice,
    QRadialGradient,
    QShortcut,
    QTabletEvent,
    QTransform,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QKeySequenceEdit,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QSplitter,
    QProgressDialog,
    QPushButton,
    QRadioButton,
    QSizeGrip,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QAbstractItemView,
    QAbstractSpinBox,
    QButtonGroup,
    QDoubleSpinBox,
    QFormLayout,
    QSpinBox,
    QStyle,
    QStyleOptionSlider,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)


# ===========================================================================
# 1. SYSTEM & DEPENDENCIES CONFIGURATION (FFmpeg Detection)
# ===========================================================================

def get_ffmpeg_path() -> str:
    """
    Locates a working FFmpeg executable across various deployment environments:
    1. PyInstaller bundled temp directory (sys._MEIPASS when frozen as onefile)
    2. Local folder next to the .exe / script
    3. Bundled imageio_ffmpeg binary package
    4. System PATH (shutil.which)
    5. Standard Windows installation fallbacks (WinGet / Program Files)
    """
    # 1. PyInstaller extracted bundle (standalone onefile executable)
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        meipass_ffmpeg = Path(sys._MEIPASS) / "ffmpeg.exe"
        if meipass_ffmpeg.is_file():
            return str(meipass_ffmpeg)

    # 2. Alongside the executable or python script
    exe_dir = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    local_ffmpeg = exe_dir / "ffmpeg.exe"
    if local_ffmpeg.is_file():
        return str(local_ffmpeg)

    # 3. imageio_ffmpeg packaged binary
    try:
        import imageio_ffmpeg
        img_ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        if img_ffmpeg and Path(img_ffmpeg).is_file():
            return str(img_ffmpeg)
    except Exception:
        pass

    # 4. System PATH
    which_ffmpeg = shutil.which("ffmpeg")
    if which_ffmpeg:
        return which_ffmpeg

    # 5. Known Windows fallback paths
    fallbacks = [
        Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Packages" / "Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe" / "ffmpeg-8.1.2-full_build" / "bin" / "ffmpeg.exe",
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
    ]
    for fb in fallbacks:
        if Path(fb).is_file():
            return str(fb)

    return "ffmpeg"


# Resolved global FFmpeg binary path
FFMPEG = get_ffmpeg_path()


# ===========================================================================
# 2. DATA MODELS & SERIALIZATION
# ===========================================================================

@dataclass
class Point:
    x: float
    y: float
    p: float  # 0..1 pressure


@dataclass
class Stroke:
    color: str
    base_width: float
    points: list[Point] = field(default_factory=list)
    eraser: bool = False
    opacity: float = 1.0  # 0..1
    hardness: float = 1.0  # 0=soft .. 1=hard


FIRST_FRAME = 1  # displayed number of every clip's first frame


class Project:
    def __init__(self) -> None:
        self.path: str | None = None
        self.fps: float = 24.0
        self.frame_count: int = 0
        self.width: int = 0
        self.height: int = 0
        self.strokes: dict[int, list[Stroke]] = {}
        self.scene_path: str | None = None
        self.user_saved: bool = False
        # Always-visible overlay layer (arcs / tracking marks) drawn on top of
        # every frame; NOT tied to any specific frame.
        self.overlay_strokes: list[Stroke] = []
        # Typed review notes: [{"start": f0, "end": f1, "text": "..."}] with
        # 0-based inclusive frame range (start == end for a single frame).
        self.text_notes: list[dict] = []
        # User frame-rate override (None = use the media's own rate)
        self.fps_override: float | None = None
        self.native_fps: float = 24.0
        # Non-destructive non-linear cut segments: list of 0-based inclusive (start, end)
        self.trim_cuts: list[tuple[int, int]] = []
        self.draft_cuts: list[tuple[int, int]] = []

    def _clamped_cuts(self, cuts: list[tuple[int, int]] | None = None) -> list[tuple[int, int]]:
        last = max(self.frame_count - 1, 0)
        out: list[tuple[int, int]] = []
        for a, b in (self.trim_cuts if cuts is None else cuts):
            ca = max(0, min(int(a), last))
            cb = max(ca, min(int(b), last))
            out.append((ca, cb))
        return out

    def is_trimmed(self) -> bool:
        """True when one or more non-destructive cut segments are active."""
        return self.frame_count > 0 and bool(self.trim_cuts)

    def active_range(self) -> tuple[int, int]:
        """0-based inclusive (start, end) of the active range (or first..last)."""
        last = max(self.frame_count - 1, 0)
        cuts = self._clamped_cuts()
        if len(cuts) == 1:
            return cuts[0]
        if cuts:
            return min(a for a, _ in cuts), max(b for _, b in cuts)
        return 0, last

    def timeline_length(self) -> int:
        """Total frames in the active (trimmed or full) timeline."""
        if self.frame_count <= 0:
            return 0
        cuts = self._clamped_cuts()
        if not cuts:
            return int(self.frame_count)
        return sum(b - a + 1 for a, b in cuts)

    def timeline_to_source(self, tl_idx: int) -> int:
        """Maps 0-based virtual timeline index to 0-based source frame index."""
        last = max(self.frame_count - 1, 0)
        cuts = self._clamped_cuts()
        if not cuts:
            return max(0, min(int(tl_idx), last))
        idx = max(0, int(tl_idx))
        offset = 0
        for a, b in cuts:
            seg_len = b - a + 1
            if idx < offset + seg_len:
                return a + (idx - offset)
            offset += seg_len
        return cuts[-1][1]

    def source_to_timeline(self, src_idx: int) -> int | None:
        """Returns the first 0-based virtual timeline index containing `src_idx`, or None."""
        cuts = self._clamped_cuts()
        if not cuts:
            last = max(self.frame_count - 1, 0)
            return max(0, min(int(src_idx), last))
        offset = 0
        for a, b in cuts:
            if a <= src_idx <= b:
                return offset + (src_idx - a)
            offset += b - a + 1
        return None

    def active_cut_at(self, tl_idx: int) -> tuple[int, tuple[int, int]] | None:
        """Returns (cut_index, (start, end)) for virtual timeline index `tl_idx`."""
        cuts = self._clamped_cuts()
        if not cuts:
            return None
        offset = 0
        for i, (a, b) in enumerate(cuts):
            seg_len = b - a + 1
            if tl_idx < offset + seg_len:
                return i, (a, b)
            offset += seg_len
        return len(cuts) - 1, cuts[-1]

    def notes_at(self, f: int) -> list[dict]:
        """Typed notes whose frame range covers frame `f`."""
        return [n for n in self.text_notes if int(n["start"]) <= int(f) <= int(n["end"])]

    def noted_frames(self) -> list[int]:
        """First frame of every typed note (timeline markers)."""
        return sorted({int(n["start"]) for n in self.text_notes})

    # Frames are 0-based internally; the clip's first frame is ALWAYS shown as 1.
    start_frame = 1  # read-only: no per-clip / per-scene start numbers

    def display_frame(self, f: int) -> int:
        """User-facing frame number for internal 0-based frame `f` (first = 1)."""
        return int(f) + FIRST_FRAME

    def strokes_at(self, f: int) -> list[Stroke]:
        return self.strokes.setdefault(f, [])

    def annotated_frames(self) -> list[int]:
        return sorted(
            f for f, ss in self.strokes.items() if any(s.points for s in ss)
        )

    def to_json(self) -> dict:
        def stroke_d(s: Stroke) -> dict:
            return {
                "color": s.color,
                "base_width": s.base_width,
                "eraser": s.eraser,
                "opacity": s.opacity,
                "hardness": float(getattr(s, "hardness", 1.0)),
                "points": [{"x": p.x, "y": p.y, "p": p.p} for p in s.points],
            }

        out = {
            "video": self.path,
            "fps": self.fps,
            "frame_count": self.frame_count,
            "width": self.width,
            "height": self.height,
            "strokes": {str(k): [stroke_d(s) for s in v] for k, v in self.strokes.items() if v},
            "overlay_strokes": [stroke_d(s) for s in self.overlay_strokes],
            "fps_override": self.fps_override,
            "text_notes": [
                {"start": int(n["start"]), "end": int(n["end"]), "text": str(n.get("text", ""))}
                for n in self.text_notes
            ],
        }
        if self.is_trimmed():
            out["trim_cuts"] = [[int(a), int(b)] for a, b in self._clamped_cuts()]
        if self.draft_cuts and self.draft_cuts != self._clamped_cuts():
            out["draft_cuts"] = [[int(a), int(b)] for a, b in self._clamped_cuts(self.draft_cuts)]
        return out

    def load_json(self, data: dict, scene_dir: Path | None = None) -> None:
        self.strokes.clear()
        video = data.get("video") or ""
        if video:
            p = Path(video)
            if not media_exists(p) and scene_dir is not None:
                alt = scene_dir / p.name
                if media_exists(alt):
                    p = alt
            self.path = str(p) if media_exists(p) else video
        # Restore timeline geometry so media-less board scenes reopen correctly
        if data.get("fps"):
            self.fps = float(data["fps"])
        if data.get("frame_count"):
            self.frame_count = int(data["frame_count"])
        if data.get("width"):
            self.width = int(data["width"])
        if data.get("height"):
            self.height = int(data["height"])
        # Older scenes may carry "start_frame": ignored — the first frame is always 1
        fo = data.get("fps_override")
        self.fps_override = float(fo) if fo else None
        def _parse_cuts(raw: object) -> list[tuple[int, int]]:
            parsed: list[tuple[int, int]] = []
            if isinstance(raw, list):
                for pair in raw:
                    try:
                        a, b = int(pair[0]), int(pair[1])
                        parsed.append((min(a, b), max(a, b)))
                    except (TypeError, ValueError, IndexError):
                        continue
            return parsed

        self.trim_cuts = _parse_cuts(data.get("trim_cuts"))
        if not self.trim_cuts and not isinstance(data.get("trim_cuts"), list):
            ts, te = data.get("trim_start"), data.get("trim_end")
            if ts is not None and te is not None:
                try:
                    a, b = int(ts), int(te)
                    self.trim_cuts = [(min(a, b), max(a, b))]
                except (TypeError, ValueError):
                    pass
        raw_draft = data.get("draft_cuts")
        self.draft_cuts = _parse_cuts(raw_draft) if isinstance(raw_draft, list) else list(self.trim_cuts)
        self.text_notes = []
        for n in data.get("text_notes", []) or []:
            try:
                a, b = int(n["start"]), int(n.get("end", n["start"]))
                self.text_notes.append({"start": min(a, b), "end": max(a, b), "text": str(n.get("text", ""))})
            except (KeyError, TypeError, ValueError):
                continue
        self.text_notes.sort(key=lambda n: (n["start"], n["end"]))
        for k, arr in data.get("strokes", {}).items():
            self.strokes[int(k)] = [
                Stroke(
                    color=s["color"],
                    base_width=s["base_width"],
                    eraser=s.get("eraser", False),
                    opacity=float(s.get("opacity", 1.0)),
                    hardness=float(s.get("hardness", 1.0)),
                    points=[Point(pt["x"], pt["y"], pt["p"]) for pt in s["points"]],
                )
                for s in arr
            ]
        self.overlay_strokes = [
            Stroke(
                color=s["color"],
                base_width=s["base_width"],
                eraser=s.get("eraser", False),
                opacity=float(s.get("opacity", 1.0)),
                hardness=float(s.get("hardness", 1.0)),
                points=[Point(pt["x"], pt["y"], pt["p"]) for pt in s["points"]],
            )
            for s in data.get("overlay_strokes", [])
        ]


# ===========================================================================
# 3. VIDEO DECODING & HELPERS
# ===========================================================================

SEQUENCE_EXTS = (".png", ".jpg", ".jpeg", ".exr", ".tif", ".tiff", ".bmp")
_SEQ_RE = re.compile(r"^(?P<head>.*?)(?P<num>\d+)(?P<tail>\.[^.]+)$")


def is_sequence_path(p: str | Path | None) -> bool:
    """True for an image-sequence pattern such as 'shot.####.png'."""
    return bool(p) and "#" in Path(str(p)).name


def sequence_pattern_for(frame_file: str | Path) -> str | None:
    """'shot.1001.png' -> 'shot.####.png' if at least 2 sibling frames exist."""
    f = Path(frame_file)
    m = _SEQ_RE.match(f.name)
    if not m or f.suffix.lower() not in SEQUENCE_EXTS:
        return None
    pat = str(f.parent / f"{m.group('head')}{'#' * len(m.group('num'))}{m.group('tail')}")
    return pat if len(sequence_files(pat)[0]) >= 2 else None


def sequence_files(pattern: str | Path) -> tuple[list[str], int]:
    """Frame files for a '#' pattern, one per frame NUMBER from first to last
    (missing numbers hold the previous frame), plus the first frame number."""
    pat = Path(str(pattern))
    name = pat.name
    i = name.index("#")
    j = i
    while j < len(name) and name[j] == "#":
        j += 1
    head, tail = name[:i], name[j:]
    found: dict[int, str] = {}
    try:
        for f in pat.parent.iterdir():
            n = f.name
            if n.startswith(head) and n.endswith(tail) and len(n) > len(head) + len(tail):
                mid = n[len(head):len(n) - len(tail)]
                if mid.isdigit():
                    found[int(mid)] = str(f)
    except OSError:
        return [], 0
    if not found:
        return [], 0
    first, last = min(found), max(found)
    files: list[str] = []
    prev = found[first]
    for k in range(first, last + 1):
        prev = found.get(k, prev)
        files.append(prev)
    return files, first


def sequence_in_folder(folder: str | Path) -> str | None:
    """Pattern of the longest image sequence inside `folder`, if any."""
    best: tuple[int, str] | None = None
    seen: set[str] = set()
    try:
        for f in sorted(Path(folder).iterdir()):
            pat = sequence_pattern_for(f) if f.is_file() else None
            if pat and pat not in seen:
                seen.add(pat)
                n = len(sequence_files(pat)[0])
                if best is None or n > best[0]:
                    best = (n, pat)
    except OSError:
        return None
    return best[1] if best else None


def media_exists(p: str | Path | None) -> bool:
    if not p:
        return False
    if is_sequence_path(p):
        return bool(sequence_files(p)[0])
    return Path(str(p)).is_file()


def media_stem(p: str | Path | None) -> str:
    """File stem for naming exports; 'shot.####.png' -> 'shot'."""
    if not p:
        return "board"
    stem = Path(str(p)).stem
    return stem.replace("#", "").rstrip("._- ") or "sequence"


def read_image_bgr(path: str) -> np.ndarray | None:
    """Reads PNG/JPG/TIFF/EXR as 8-bit BGR (EXR/float: linear -> sRGB, clipped)."""
    img = cv2.imread(str(path), cv2.IMREAD_UNCHANGED | cv2.IMREAD_ANYDEPTH | cv2.IMREAD_ANYCOLOR)
    if img is None:
        return None
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    elif img.shape[2] == 4:
        img = img[:, :, :3]
    if img.dtype == np.uint8:
        return np.ascontiguousarray(img)
    if img.dtype == np.uint16:
        return (img >> 8).astype(np.uint8)
    lin = np.clip(img.astype(np.float32), 0.0, 1.0)
    srgb = np.where(lin <= 0.0031308, lin * 12.92, 1.055 * np.power(lin, 1.0 / 2.4) - 0.055)
    return np.ascontiguousarray((srgb * 255.0 + 0.5).astype(np.uint8))


class _SequenceCapture:
    """Stand-in for cv2.VideoCapture over an image sequence (only release())."""

    def __init__(self, files: list[str]) -> None:
        self.files = files

    def release(self) -> None:
        self.files = []

    def isOpened(self) -> bool:
        return bool(self.files)


class VideoReader:
    """
    Frame-accurate video frame reader using OpenCV VideoCapture.

    Seeking strategy (robust against long-GOP / B-frame H.264, MOV edit lists
    and backends whose CAP_PROP_POS_FRAMES seeks land a few frames off):
      * Sequential next frame / short forward hops are decoded forward.
      * Random access seeks a little BEFORE the target (pre-roll), then decodes
        forward, identifying every decoded frame by its presentation timestamp
        (CAP_PROP_POS_MSEC) rather than trusting the seek. If the seek landed
        past the target the pre-roll grows; as a last resort the file is
        re-opened and decoded from frame 0.
      * Every frame decoded on the way is kept in a small LRU cache, so
        stepping backwards right after a seek is instant.
    """
    PREROLL = 12            # frames decoded before a random-access target
    FORWARD_DECODE = 48     # forward hops up to this many frames never seek
    CACHE_BYTES = 384 * 1024 * 1024

    def __init__(self) -> None:
        self.cap: cv2.VideoCapture | None = None
        self.path: str | None = None
        self.fps: float = 24.0
        self.count: int = 0
        self._last_idx = -1
        self._last_bgr: np.ndarray | None = None
        self._t0_ms = 0.0
        self._ts_ok = True
        self._cache: "OrderedDict[int, np.ndarray]" = OrderedDict()
        self._cache_max = 64
        self.is_sequence = False


    def open(self, path: str) -> tuple[int, float, int, int]:
        """Opens a video file or image-sequence pattern; returns (frame_count, fps, width, height)."""
        self.close()
        if is_sequence_path(path):
            return self._open_sequence(path)
        self.is_sequence = False
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            raise RuntimeError(f"Could not open video:\n{path}")
        self.cap = cap
        self.path = path
        self._last_idx = -1
        fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
        if fps <= 1e-3:
            fps = 24.0
        self.fps = float(fps)
        count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        # Timestamp of frame 0 — later frames are identified relative to it
        self._t0_ms = 0.0
        self._ts_ok = True
        ok, bgr = cap.read()
        if ok and bgr is not None:
            self._t0_ms = float(cap.get(cv2.CAP_PROP_POS_MSEC) or 0.0)
            self._last_idx = 0
            self._last_bgr = bgr
            frame_bytes = max(1, int(bgr.nbytes))
            self._cache_max = int(min(max(self.CACHE_BYTES // frame_bytes, 8), 240))
            self._cache_put(0, bgr)
            # Backends without usable timestamps report a constant POS_MSEC;
            # fall back to sequential counting for those.
            ok2, bgr2 = cap.read()
            if ok2 and bgr2 is not None:
                ms2 = float(cap.get(cv2.CAP_PROP_POS_MSEC) or 0.0)
                self._ts_ok = ms2 > self._t0_ms
                self._last_idx = 1
                self._last_bgr = bgr2
                self._cache_put(1, bgr2)
            if not w or not h:
                h, w = bgr.shape[:2]
        self.count = count
        return count, fps, w, h

    def _open_sequence(self, pattern: str) -> tuple[int, float, int, int]:
        files, first = sequence_files(pattern)
        if not files:
            raise RuntimeError(f"No frames found for image sequence:\n{pattern}")
        bgr = read_image_bgr(files[0])
        if bgr is None:
            raise RuntimeError(f"Could not read image:\n{files[0]}")
        self.cap = _SequenceCapture(files)  # type: ignore[assignment]
        self.path = pattern
        self.is_sequence = True
        self.fps = 24.0
        self.count = len(files)
        h, w = bgr.shape[:2]
        self._cache_max = int(min(max(self.CACHE_BYTES // max(1, bgr.nbytes), 8), 240))
        self._cache_put(0, bgr)
        self._last_idx = 0
        self._last_bgr = bgr
        return self.count, self.fps, w, h

    # -- cache ---------------------------------------------------------------
    def _cache_put(self, idx: int, bgr: np.ndarray) -> None:
        self._cache[idx] = bgr
        self._cache.move_to_end(idx)
        while len(self._cache) > self._cache_max:
            self._cache.popitem(last=False)

    def _cache_get(self, idx: int) -> np.ndarray | None:
        bgr = self._cache.get(idx)
        if bgr is not None:
            self._cache.move_to_end(idx)
        return bgr

    # -- decoding ------------------------------------------------------------
    def _decoded_index(self, fallback: int) -> int:
        """Index of the frame just returned by read(), from its timestamp."""
        if self._ts_ok:
            ms = self.cap.get(cv2.CAP_PROP_POS_MSEC) if self.cap is not None else -1.0
            if ms is not None and ms >= 0.0:
                return int(round((float(ms) - self._t0_ms) * self.fps / 1000.0))
        return fallback

    def _read_next(self) -> tuple[int, np.ndarray | None]:
        """Decodes one frame forward; returns (index, bgr) and caches it."""
        ok, bgr = self.cap.read()
        if not ok or bgr is None:
            return -1, None
        idx = self._decoded_index(self._last_idx + 1)
        self._last_idx = idx
        self._last_bgr = bgr
        self._cache_put(idx, bgr)
        return idx, bgr

    def _decode_forward_to(self, index: int) -> np.ndarray | None:
        """Decodes forward from the current position until `index` is reached."""
        guard = 0
        while guard < 100000:
            guard += 1
            idx, bgr = self._read_next()
            if bgr is None:
                return None
            if idx == index:
                return bgr
            if idx > index:
                return None  # overshoot — caller re-seeks earlier
        return None

    def _seek_decode(self, index: int) -> np.ndarray | None:
        preroll = self.PREROLL
        for _attempt in range(3):
            start = max(0, index - preroll)
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, start)
            self._last_idx = start - 1
            bgr = self._decode_forward_to(index)
            if bgr is not None:
                return bgr
            if start == 0:
                break
            preroll *= 4
        # Last resort: re-open and decode from the very first frame.
        self.cap.release()
        self.cap = cv2.VideoCapture(self.path)
        self._last_idx = -1
        if not self.cap.isOpened():
            return None
        return self._decode_forward_to(index)

    def frame(self, index: int) -> np.ndarray | None:
        """Retrieves raw BGR frame by index (0-based), frame-accurately."""
        if self.cap is None:
            return None
        index = max(0, int(index))
        hit = self._cache_get(index)
        if hit is not None:
            return hit
        if self.is_sequence:
            files = getattr(self.cap, "files", [])
            if not files:
                return None
            bgr = read_image_bgr(files[min(index, len(files) - 1)])
            if bgr is None:
                return self._last_bgr
            self._cache_put(index, bgr)
            self._last_idx, self._last_bgr = index, bgr
            return bgr
        if self._last_idx < index <= self._last_idx + self.FORWARD_DECODE:
            bgr = self._decode_forward_to(index)
        else:
            bgr = None
        if bgr is None:
            bgr = self._seek_decode(index)
        if bgr is None:
            # Past the real end (container frame counts can over-report)
            return self._last_bgr
        return bgr

    def close(self) -> None:
        """Releases the video capture resource."""
        if self.cap is not None:
            self.cap.release()
            self.cap = None
        self._last_idx = -1
        self._last_bgr = None
        self._cache.clear()


def bgr_to_qimage(bgr: np.ndarray) -> QImage:
    """Converts an OpenCV BGR numpy array to a Qt QImage (RGB888)."""
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    h, w, ch = rgb.shape
    return QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888).copy()


IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".webp")


def _is_image_path(p: str | Path) -> bool:
    """True if `p` looks like a still image InkIt can open as a drawable canvas."""
    if "#" in Path(str(p)).name:
        return False  # image-sequence pattern, opened like a clip
    return str(p).lower().endswith(IMAGE_EXTS)


DEFAULT_PRESSURE_CURVE = [[0.0, 0.02], [1.0, 1.0]]  # hairline at zero press -> full pen size


def normalize_pressure_curve(curve) -> list[list[float]]:
    """Clamps/sorts curve points to [x,y] in [0,1] with endpoints pinned at x=0 and x=1."""
    pts: list[list[float]] = []
    for pt in (curve or []):
        try:
            x, y = float(pt[0]), float(pt[1])
        except Exception:
            continue
        pts.append([min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0)])
    if len(pts) < 2:
        return [list(p) for p in DEFAULT_PRESSURE_CURVE]
    pts.sort(key=lambda q: q[0])
    pts[0][0] = 0.0
    out = [pts[0]]
    for q in pts[1:-1]:
        if q[0] - out[-1][0] >= 0.02 and out[-1][0] <= 0.98:
            out.append(q)
    last = pts[-1]
    if out[-1][0] > 0.98:
        out.pop()
    out.append([1.0, last[1]])
    return out


def eval_pressure_curve(curve, p: float) -> float:
    """Maps raw stylus pressure p (0..1) to a width fraction of the selected pen size."""
    pts = normalize_pressure_curve(curve)
    p = min(max(float(p), 0.0), 1.0)
    for i in range(1, len(pts)):
        x0, y0 = pts[i - 1]
        x1, y1 = pts[i]
        if p <= x1 or i == len(pts) - 1:
            t = 0.0 if x1 <= x0 else (p - x0) / (x1 - x0)
            return min(max(y0 + (y1 - y0) * t, 0.0), 1.0)
    return pts[-1][1]


def config_dir() -> Path:
    """Returns application config folder (%APPDATA%/InkIt), migrating old settings if found."""
    p = Path.home() / "AppData" / "Roaming" / "InkIt"
    old = Path.home() / "AppData" / "Roaming" / "FrameNotes"
    if not p.exists() and old.exists():
        try:
            p.mkdir(parents=True, exist_ok=True)
            for name in ("settings.json", "shortcuts.json"):
                src = old / name
                if src.is_file() and not (p / name).exists():
                    (p / name).write_bytes(src.read_bytes())
        except Exception:
            p.mkdir(parents=True, exist_ok=True)
    else:
        p.mkdir(parents=True, exist_ok=True)
    return p


# ===========================================================================
# ██ SHORTCUTS / LABELS / DESCRIPTIONS / ICONS — SINGLE SOURCE OF TRUTH ██
#
# HOW TO ADD OR CHANGE A SHORTCUT
#   1. Edit DEFAULT_SHORTCUTS below ("key": "Ctrl+Shift+X").
#   2. The Settings ▸ Shortcuts editor lists every entry automatically and
#      persists user overrides to config_dir()/shortcuts.json.
#
# HOW TO ADD A WHOLE NEW COMMAND
#   1. Add one line to each: DEFAULT_SHORTCUTS, ACTION_LABELS,
#      ACTION_DESCRIPTIONS (status-bar/tooltip text).
#   2. In _build_menus():  self._act("<key>", handler)   — that's all.
#
# BUTTON ↔ SHORTCUT LINKING
#   BUTTON_ACTION_KEYS maps a widget attribute (e.g. "btn_onion") to an action
#   key. _apply_shortcuts() then appends "[shortcut]" to that button's tooltip
#   and sets its statusTip so hovering shows what it does in the status bar.
#
# ICON FILES
#   Every icon kind is exported to <app folder>/icons/<kind>.png by
#   ensure_icon_assets() (runs once at startup). Replace a PNG there to
#   reskin that button — the loader prefers your file over the built-in
#   vector art. icons/names.txt documents every file.
# ===========================================================================

DEFAULT_SHORTCUTS: dict[str, str] = {
    # -- File ---------------------------------------------------------
    "open_video": "Ctrl+O",
    "open_scene": "Ctrl+Shift+O",
    "save_scene": "Ctrl+S",
    "export": "Ctrl+E",
    "quit": "Ctrl+Q",
    # -- Edit ---------------------------------------------------------
    "undo": "Ctrl+Z",
    "redo": "Ctrl+Shift+Z",
    "clear_frame": "Delete",
    "clear_overlay": "Ctrl+Shift+Delete",
    # -- Tools --------------------------------------------------------
    "pen": "B",
    "overlay": "Alt+O",
    "brush_smaller": "[",
    "brush_larger": "]",
    "pick_color": "C",
    # -- View ---------------------------------------------------------
    "toggle_notes": "H",
    "zoom_mode": "Z",
    "pan_mode": "X",
    "reset_view": "Ctrl+0",
    "flip_h": "F",
    "flip_v": "Shift+F",
    "onion": "O",
    "frame_overlay": "Ctrl+Shift+H",
    "always_on_top": "Ctrl+Shift+A",
    "queue_panel": "Ctrl+L",
    "time_mode": "Ctrl+T",
    "goto_frame": "Ctrl+G",
    "compare_mode": "Ctrl+Shift+C",
    "compare_load": "Ctrl+Shift+B",
    "export_frames": "Ctrl+Shift+E",
    "set_fps": "Ctrl+Alt+F",
    "open_sequence": "Ctrl+Alt+O",
    "add_note": "N",
    "notes_panel": "Ctrl+Shift+N",
    "trim_timeline": "Ctrl+Shift+K",
    "export_review": "Ctrl+Shift+R",
    "show_thumbs": "Ctrl+Shift+T",
    "settings": "Ctrl+,",
    # -- Playback -----------------------------------------------------
    "play_pause": "Space",
    "prev_frame": "Left",
    "next_frame": "Right",
    "prev_drawing": "Down",
    "next_drawing": "Up",
    "prev_shot": "Alt+Up",
    "next_shot": "Alt+Down",
    "toggle_loop": "L",
    # -- Pen colors ----------------------------------------------------
    "pen_color_1": "1",
    "pen_color_2": "2",
    "pen_color_3": "3",
    "pen_color_4": "4",
}

ACTION_LABELS: dict[str, str] = {
    "open_video": "Open…",
    "open_scene": "Open scene",
    "save_scene": "Save scene",
    "export": "Export with notes",
    "quit": "Quit",
    "undo": "Undo stroke",
    "redo": "Redo stroke",
    "clear_frame": "Clear frame",
    "clear_overlay": "Clear overlay layer",
    "pen": "Pen ↔ Eraser (toggle)",
    "overlay": "Overlay layer on/off",
    "brush_smaller": "Smaller brush",
    "brush_larger": "Larger brush",
    "pick_color": "Pick color from screen",
    "toggle_notes": "Toggle notes visibility",
    "zoom_mode": "View nav on/off",
    "pan_mode": "View nav on/off",
    "reset_view": "Reset zoom & pan",
    "flip_h": "Flip horizontal (Left / Right)",
    "flip_v": "Flip vertical (Up / Down)",
    "onion": "Onion skin",
    "frame_overlay": "Frame counter overlay",
    "always_on_top": "Always on Top",
    "queue_panel": "Shot list",
    "time_mode": "Frames / time display",
    "goto_frame": "Go to frame…",
    "compare_mode": "Compare mode (cycle)",
    "compare_load": "Compare A/B: load B…",
    "export_frames": "Export annotated frames…",
    "set_fps": "Frame rate…",
    "open_sequence": "Open image sequence…",
    "add_note": "Add note…",
    "notes_panel": "Review Notes panel",
    "trim_timeline": "Cut / Trim timeline…",
    "export_review": "Export review sheet…",
    "show_thumbs": "Show thumbnails",
    "settings": "Settings…",
    "play_pause": "Play / pause",
    "prev_frame": "Previous frame",
    "next_frame": "Next frame",
    "prev_drawing": "Previous drawing",
    "next_drawing": "Next drawing",
    "prev_shot": "Previous shot",
    "next_shot": "Next shot",
    "toggle_loop": "Loop playback",
    "pen_color_1": "Pen color 1",
    "pen_color_2": "Pen color 2",
    "pen_color_3": "Pen color 3",
    "pen_color_4": "Pen color 4",
}

# Status-bar sentence shown while hovering the control (and used in tooltips).
ACTION_DESCRIPTIONS: dict[str, str] = {
    "open_video": "Open a video clip or still image",
    "open_scene": "Open a saved InkIt scene",
    "save_scene": "Save annotations as an InkIt scene",
    "export": "Export the video/image with notes burned in",
    "quit": "Close InkIt (autosaves first)",
    "undo": "Undo the last stroke on this frame",
    "redo": "Re-apply the last undone stroke",
    "clear_frame": "Erase all drawings on this frame",
    "clear_overlay": "Erase all marks on the always-visible overlay layer",
    "pen": "Toggle between pen and eraser — [ and ] resize the brush",
    "overlay": "Toggle the overlay layer — marks stay visible on every frame",
    "brush_smaller": "Decrease brush size",
    "brush_larger": "Increase brush size",
    "pick_color": "Eyedropper — hover anywhere on screen, click to set the pen color",
    "toggle_notes": "Show or hide all drawings",
    "zoom_mode": "Toggle View nav — middle-drag pans, right-drag zooms, double-click resets",
    "pan_mode": "Toggle View nav — middle-drag pans, right-drag zooms, double-click resets",
    "reset_view": "Reset zoom & pan to fit",
    "flip_h": "Mirror canvas horizontally (Left ↔ Right)",
    "flip_v": "Mirror canvas vertically (Up ↕ Down)",
    "onion": "Ghost nearby drawings for reference",
    "frame_overlay": "Frame counter badge in the canvas corner",
    "always_on_top": "Keep the InkIt window above all other windows",
    "queue_panel": "Show or hide the shot list panel",
    "time_mode": "Switch timeline between frames and timecode",
    "goto_frame": "Type a frame number to jump to",
    "compare_mode": "Cycle the A/B compare view (wipe / side by side / overlay / B only / A only)",
    "compare_load": "Load a second clip / sequence to compare against, frame-locked",
    "export_frames": "Write every drawn / noted frame as PNG plus a contact sheet",
    "set_fps": "Override the playback / export frame rate",
    "open_sequence": "Open a numbered PNG / JPG / EXR / TIFF sequence as a clip",
    "add_note": "Add a typed note on the current frame or a frame range",
    "notes_panel": "Show / hide the typed review notes sidebar",
    "trim_timeline": "Non-destructively trim the timeline to a frame range (or cancel to restore full clip)",
    "export_review": "Export typed notes + drawn frames as CSV and an HTML sheet with thumbnails",
    "show_thumbs": "Show or hide shot list thumbnails",
    "settings": "Open the settings dialog",
    "play_pause": "Play or pause playback",
    "prev_frame": "Step one frame back",
    "next_frame": "Step one frame forward",
    "prev_drawing": "Jump to the previous drawing",
    "next_drawing": "Jump to the next drawing",
    "prev_shot": "Go to the previous shot in the shot list",
    "next_shot": "Go to the next shot in the shot list",
    "toggle_loop": "Loop playback at the end",
    "pen_color_1": "Switch to pen color slot 1",
    "pen_color_2": "Switch to pen color slot 2",
    "pen_color_3": "Switch to pen color slot 3",
    "pen_color_4": "Switch to pen color slot 4",
}

# Toolbar/playback buttons linked to their action keys (tooltip + status bar).
BUTTON_ACTION_KEYS: dict[str, str] = {
    "btn_tool": "pen",
    "btn_overlay": "overlay",
    "btn_view": "zoom_mode",
    "btn_onion": "onion",
    "btn_picker": "pick_color",
    "btn_clear": "clear_frame",
    "btn_hide": "toggle_notes",
    "btn_play": "play_pause",
    "btn_prev": "prev_frame",
    "btn_next": "next_frame",
    "btn_prev_draw": "prev_drawing",
    "btn_next_draw": "next_drawing",
    "btn_loop": "toggle_loop",
    "btn_trim": "trim_timeline",
    "btn_flip_h": "flip_h",
    "btn_flip_v": "flip_v",
    "btn_q_thumbs": "show_thumbs",
}


# Dark / light UI palettes. Keys are referenced by the window stylesheet and
# dynamic restylers; canvas painting reads the same values via Canvas.theme.
THEMES: dict[str, dict[str, str]] = {
    "dark": {
        "bg": "#111318", "panel": "#181b21", "wrap": "#1e222a",
        "card": "#242832", "card_hover": "#2e3340",
        "border": "#2a2f3d", "sep": "#343a4a",
        "list_bg": "#14171d", "text": "#e6e9f2", "subtext": "#a5acc0",
        "muted": "#6c7387", "accent": "#3b66f5",
    },
    "light": {
        "bg": "#f2f2f5", "panel": "#fafafc", "wrap": "#e9e9ee",
        "card": "#ffffff", "card_hover": "#dfe0e8",
        "border": "#c6c7cf", "sep": "#b4b5bf",
        "list_bg": "#ffffff", "text": "#222226", "subtext": "#55555c",
        "muted": "#8a8a92", "accent": "#3d5afe",
    },
}


# ===========================================================================
# 4. CUSTOM UI WIDGETS & DIALOGS
# ===========================================================================

# ---------------------------------------------------------------------------
# [WIDGET] TimelineSlider: Timeline scrubber with drawing indicators
# ---------------------------------------------------------------------------
class TimelineSlider(QSlider):
    """
    Custom horizontal QSlider representing the video timeline.
    Draws yellow dots above frames that contain annotations/drawings.
    Supports instant click-to-position scrubbing.
    """
    def __init__(self, orientation: Qt.Orientation, parent=None) -> None:
        super().__init__(orientation, parent)
        self.marks: set[int] = set()
        self.note_marks: list[tuple[int, int]] = []  # typed-note (start, end) ranges
        self.setPageStep(1)
        self.setSingleStep(1)

    def _value_at(self, x: float) -> int:
        """Calculates frame value corresponding to horizontal pixel x."""
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderGroove, self
        )
        handle = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderHandle, self
        )
        span = max(1, groove.width() - handle.width())
        pos = x - groove.x() - handle.width() / 2
        return QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), int(pos), int(span), False)

    def mousePressEvent(self, ev) -> None:
        """Immediate jump on left click."""
        if ev.button() == Qt.MouseButton.LeftButton:
            self.setSliderDown(True)
            self.setValue(self._value_at(ev.position().x()))
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:
        """Continuous scrubbing while dragging."""
        if self.isSliderDown() and ev.buttons() & Qt.MouseButton.LeftButton:
            self.setValue(self._value_at(ev.position().x()))
            ev.accept()
            return
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self.setSliderDown(False)
            ev.accept()
            return
        super().mouseReleaseEvent(ev)

    def set_marks(self, frames: list[int] | set[int]) -> None:
        """Updates frame numbers that have drawings and repaints markers."""
        nxt = set(frames)
        if nxt != self.marks:
            self.marks = nxt
            self.update()

    def set_note_marks(self, ranges: list[tuple[int, int]]) -> None:
        """Updates typed-note ranges drawn as cyan ticks under the groove."""
        nxt = sorted((int(a), int(b)) for a, b in ranges)
        if nxt != self.note_marks:
            self.note_marks = nxt
            self.update()

    def paintEvent(self, ev) -> None:
        """Paints standard slider groove/handle and overlays yellow drawing marker dots."""
        super().paintEvent(ev)
        if (not self.marks and not self.note_marks) or self.maximum() <= self.minimum():
            return
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderGroove, self
        )
        handle = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderHandle, self
        )
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        span = max(1, groove.width() - handle.width())
        x0 = groove.x() + handle.width() / 2
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#ffcc00"))  # Yellow marker dot color
        for f in self.marks:
            x = QStyle.sliderPositionFromValue(self.minimum(), self.maximum(), int(f), int(span), False)
            p.drawEllipse(QPointF(x0 + x, groove.center().y()), 3.2, 3.2)
        # Typed notes: cyan bar under the groove spanning the note's range
        p.setBrush(QColor("#33d6ff"))
        y = groove.center().y() + 6.0
        for a, b in self.note_marks:
            xa = QStyle.sliderPositionFromValue(self.minimum(), self.maximum(), int(a), int(span), False)
            xb = QStyle.sliderPositionFromValue(self.minimum(), self.maximum(), int(min(b, self.maximum())), int(span), False)
            p.drawRoundedRect(QRectF(x0 + xa - 2.5, y - 1.5, max(5.0, xb - xa + 5.0), 3.0), 1.5, 1.5)
        p.end()


# ---------------------------------------------------------------------------
# [DIALOG] ShortcutDialog: Keyboard Shortcut Configuration Modal
# ---------------------------------------------------------------------------
class ShortcutDialog(QDialog):
    """Interactive modal dialog displaying a table of actions and key sequence editors."""
    def __init__(self, current: dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Shortcuts")
        self.resize(520, 520)
        self._edits: dict[str, QKeySequenceEdit] = {}
        layout = QVBoxLayout(self)
        hint = QLabel("Click a shortcut and press the keys you want. Existing shortcuts are shown.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        table = QTableWidget(len(ACTION_LABELS), 2)
        table.setHorizontalHeaderLabels(["Action", "Shortcut"])
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        for row, key in enumerate(ACTION_LABELS):
            name = QTableWidgetItem(ACTION_LABELS[key])
            name.setFlags(Qt.ItemFlag.ItemIsEnabled)
            table.setItem(row, 0, name)
            edit = QKeySequenceEdit()
            seq = current.get(key, DEFAULT_SHORTCUTS.get(key, ""))
            if seq:
                edit.setKeySequence(QKeySequence(seq))
            table.setCellWidget(row, 1, edit)
            self._edits[key] = edit
        layout.addWidget(table)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.RestoreDefaults
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.RestoreDefaults).clicked.connect(self._defaults)
        layout.addWidget(buttons)

    def _defaults(self) -> None:
        """Resets all shortcut input fields to standard default bindings."""
        for key, edit in self._edits.items():
            edit.setKeySequence(QKeySequence(DEFAULT_SHORTCUTS.get(key, "")))

    def result_map(self) -> dict[str, str]:
        """Collects current key sequences from all table fields."""
        out: dict[str, str] = {}
        for key, edit in self._edits.items():
            out[key] = edit.keySequence().toString(QKeySequence.SequenceFormat.NativeText)
        return out


# ---------------------------------------------------------------------------
# [WIDGET] PressureCurveEdit: Krita/Photoshop-style pressure response editor
# ---------------------------------------------------------------------------

class PressureCurveEdit(QWidget):
    """Editable pressure→width curve. Drag handles, double-click adds, right-click removes."""

    curveChanged = Signal()
    MAX_POINTS = 8

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.points = [list(p) for p in DEFAULT_PRESSURE_CURVE]
        self._drag: int = -1
        self.setStyleSheet("background:#1a1a1c; border:1px solid #3a3a42; border-radius:4px;")

    # -- mapping helpers ---------------------------------------------------

    def _plot_rect(self) -> QRectF:
        m = 16.0
        return QRectF(m, m, max(10.0, self.width() - 2 * m), max(10.0, self.height() - 2 * m))

    def _to_px(self, pt) -> QPointF:
        r = self._plot_rect()
        return QPointF(r.x() + pt[0] * r.width(), r.y() + (1.0 - pt[1]) * r.height())

    def _from_px(self, pos: QPointF):
        r = self._plot_rect()
        x = min(max((pos.x() - r.x()) / max(1.0, r.width()), 0.0), 1.0)
        y = min(max(1.0 - (pos.y() - r.y()) / max(1.0, r.height()), 0.0), 1.0)
        return [x, y]

    def _hit_index(self, pos: QPointF) -> int | None:
        for i, pt in enumerate(self.points):
            if (self._to_px(pt) - pos).manhattanLength() < 24:
                return i
        return None

    # -- public API ---------------------------------------------------------

    def set_curve(self, pts) -> None:
        self.points = normalize_pressure_curve(pts)
        self.update()

    def curve(self) -> list[list[float]]:
        return normalize_pressure_curve(self.points)

    # -- mouse editing ------------------------------------------------------

    def mousePressEvent(self, ev) -> None:
        pos = ev.position()
        if ev.button() == Qt.MouseButton.RightButton:
            hit = self._hit_index(pos)
            if hit is not None and 0 < hit < len(self.points) - 1 and len(self.points) > 2:
                del self.points[hit]
                self.update()
                self.curveChanged.emit()
            return
        if ev.button() != Qt.MouseButton.LeftButton:
            return
        hit = self._hit_index(pos)
        if hit is None and len(self.points) < self.MAX_POINTS:
            cand = self._from_px(pos)
            insert_at = len(self.points)
            for i, pt in enumerate(self.points):
                if cand[0] < pt[0]:
                    insert_at = i
                    break
            too_close = any(abs(cand[0] - q[0]) < 0.04 for q in self.points)
            if not too_close:
                self.points.insert(insert_at, cand)
                hit = insert_at
                self.update()
                self.curveChanged.emit()
        if hit is None:
            hit = self._nearest(pos)
        self._drag = hit
        if hit is not None:
            self._drag_to(pos)

    def mouseMoveEvent(self, ev) -> None:
        if self._drag is not None:
            self._drag_to(ev.position())

    def mouseReleaseEvent(self, ev) -> None:
        self._drag = -1

    def _nearest(self, pos: QPointF) -> int | None:
        best, best_d = None, 1e9
        for i, pt in enumerate(self.points):
            d = (self._to_px(pt) - pos).manhattanLength()
            if d < best_d:
                best, best_d = i, d
        return best

    def _drag_to(self, pos: QPointF) -> None:
        i = self._drag
        if not (0 <= i < len(self.points)):
            return
        x, y = self._from_px(pos)
        first, last = (i == 0), (i == len(self.points) - 1)
        lo = 0.02 if not first else 0.0
        hi = 0.98 if not last else 1.0
        prev_x = self.points[i - 1][0] if i > 0 else 0.0
        next_x = self.points[i + 1][0] if i < len(self.points) - 1 else 1.0
        x = min(max(x, prev_x + 0.02, lo), max(next_x - 0.02, hi))
        y = min(max(y, 0.0), 1.0)
        self.points[i] = [x, y]
        self.points = normalize_pressure_curve(self.points)
        idx = min(range(len(self.points)), key=lambda k: abs(self.points[k][0] - x))
        self._drag = idx
        self.update()
        self.curveChanged.emit()

    # -- painting -----------------------------------------------------------

    def paintEvent(self, ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(QColor("#55555f"), 1))
        for gx in range(1, 4):
            x = self._to_px([gx / 4.0, 0.0]).x()
            p.drawLine(QPointF(x, self._plot_rect().top()), QPointF(x, self._plot_rect().bottom()))
        for gy in range(1, 4):
            y = self._to_px([0.0, gy / 4.0]).y()
            p.drawLine(QPointF(self._plot_rect().left(), y), QPointF(self._plot_rect().right(), y))
        p.setPen(QPen(QColor("#8a8a95"), 1))
        p.drawText(QRectF(0, self.height() - 15, self.width(), 14), Qt.AlignmentFlag.AlignCenter, "pen pressure →")
        p.save()
        p.translate(11, self.height() / 2.0)
        p.rotate(-90)
        p.drawText(QRectF(-60, -40, 120, 14), Qt.AlignmentFlag.AlignCenter, "stroke width")
        p.restore()
        p.setPen(QPen(QColor("#e6e6ee"), 2))
        poly = [self._to_px(q) for q in self.points]
        for a, b in zip(poly, poly[1:]):
            p.drawLine(a, b)
        for pt in self.points:
            c = self._to_px(pt)
            p.setBrush(QBrush(QColor("#ffffff" if self._drag != self.points.index(pt) else "#ffd166")))
            p.setPen(QPen(QColor("#202028"), 1))
            p.drawEllipse(c, 4.5, 4.5)


# ---------------------------------------------------------------------------
# [DIALOG] SettingsDialog: Sidebar layout with Autosave / Cursor / Pen / Shortcuts pages
# ---------------------------------------------------------------------------
class SettingsDialog(QDialog):
    """Settings window with a left navigation sidebar and stacked pages."""

    def __init__(self, current: Path, default: Path, cursor: dict | None = None, shortcuts: dict | None = None, parent=None, autodelete: bool = True, max_days: int = 90, onion_opacity: int = 35, open_behavior: str = "replace") -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.resize(660, 540)
        self._default = default
        self.deleted = False
        cursor = cursor or {}

        root = QVBoxLayout(self)
        body = QHBoxLayout()
        body.setSpacing(10)
        root.addLayout(body, 1)

        # --- Left navigation sidebar -------------------------------------
        self._nav = QListWidget()
        self._nav.setFixedWidth(128)
        self._nav.setObjectName("settingsNav")
        self._nav.setStyleSheet(
            "QListWidget#settingsNav { background: #16161a; border: 1px solid #3a3a42;"
            " border-radius: 4px; outline: 0; font-weight: 600; }"
            "QListWidget#settingsNav::item { padding: 8px 10px; color: #bbbbbb; }"
            "QListWidget#settingsNav::item:selected { background: #2a3ec4; color: #ffffff;"
            " border-radius: 3px; }"
        )
        for title in ("Autosave", "Files", "Cursor", "Pen", "Onion Skinning", "Shortcuts"):
            self._nav.addItem(title)
        body.addWidget(self._nav)

        # --- Stacked pages ------------------------------------------------
        self._stack = QStackedWidget()
        body.addWidget(self._stack, 1)
        self._stack.addWidget(self._build_autosave_page(current, autodelete, max_days))
        self._stack.addWidget(self._build_files_page(open_behavior))
        self._stack.addWidget(self._build_cursor_page(cursor))
        self._stack.addWidget(self._build_pen_page(cursor))
        self._stack.addWidget(self._build_onion_page(cursor, onion_opacity))
        self._stack.addWidget(self._build_shortcuts_page(shortcuts or {}))

        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        root.addWidget(box)

        self._nav.currentRowChanged.connect(self._stack.setCurrentIndex)
        self._nav.setCurrentRow(0)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        self.custom_edit.textChanged.connect(self._update_preview)
        self._on_mode_changed()

    # -- Page builders ------------------------------------------------------

    def _page(self) -> tuple[QWidget, QVBoxLayout]:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        return w, v

    def _build_autosave_page(self, current: Path, autodelete: bool = True, max_days: int = 90) -> QWidget:
        page, av = self._page()
        av.addWidget(QLabel("Autosave location"))
        row = QHBoxLayout()
        self.path_edit = QLineEdit(str(current))
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        row.addWidget(self.path_edit, 1)
        row.addWidget(browse)
        av.addLayout(row)
        btns = QHBoxLayout()
        use_def = QPushButton("Default")
        use_def.clicked.connect(self._use_default)
        delete = QPushButton("Delete autosave notes…")
        delete.clicked.connect(self._delete_notes)
        btns.addWidget(use_def)
        btns.addWidget(delete)
        btns.addStretch(1)
        av.addLayout(btns)

        # --- Auto-delete old autosave files (age in days, 1..365) ----------
        arow = QHBoxLayout()
        self.autodelete_cb = QCheckBox("Auto-delete autosaves older than")
        self.autodelete_cb.setChecked(bool(autodelete))
        self.autodelete_cb.setToolTip("Purge autosave files older than the age below")
        self.days_spin = QSpinBox()
        self.days_spin.setRange(1, 365)
        self.days_spin.setValue(int(max_days))
        self.days_spin.setSuffix(" days")
        self.days_spin.setEnabled(bool(autodelete))
        self.autodelete_cb.toggled.connect(self.days_spin.setEnabled)
        arow.addWidget(self.autodelete_cb)
        arow.addWidget(self.days_spin)
        arow.addStretch(1)
        av.addLayout(arow)
        av.addStretch(1)
        return page

    def autodelete_settings(self) -> tuple[bool, int]:
        """Returns (enabled, max_age_days) for autosave auto-deletion."""
        return bool(self.autodelete_cb.isChecked()), int(self.days_spin.value())

    def _build_files_page(self, open_behavior: str) -> QWidget:
        """Opening behavior: what happens when a media file is double-clicked
        while another InkIt window is already running."""
        page, fv = self._page()
        title = QLabel("When double-clicking a media file while InkIt is already open")
        title.setWordWrap(True)
        title.setStyleSheet("font-weight: 600;")
        fv.addWidget(title)

        self.behavior_group = QButtonGroup(self)
        self._behavior_radios: dict[str, QRadioButton] = {}
        options = [
            (
                "replace",
                "Replace the current clip",
                "The clicked video/image replaces what is currently open in this window.",
            ),
            (
                "queue",
                "Add to shot list & switch",
                "The file is added to the shot list and becomes the active clip.",
            ),
            (
                "new_instance",
                "Open a new window",
                "A new InkIt window opens with the file — multiple windows run side by side.",
            ),
        ]
        for value, label, hint in options:
            radio = self._behavior_radios[value] = QRadioButton(label)
            radio.setToolTip(hint)
            if value == open_behavior:
                radio.setChecked(True)
            self.behavior_group.addButton(radio, id=len(self._behavior_radios))
            fv.addWidget(radio)
            note = QLabel(hint)
            note.setWordWrap(True)
            note.setStyleSheet("color:#888888;")
            note.setContentsMargins(22, 0, 0, 8)
            fv.addWidget(note)
        fv.addStretch(1)
        return page

    def open_behavior_result(self) -> str:
        """Returns the selected double-click behavior ('replace', 'queue' or 'new_instance')."""
        for value, radio in self._behavior_radios.items():
            if radio.isChecked():
                return value
        return "replace"

    def _build_cursor_page(self, cursor: dict) -> QWidget:
        page, cv = self._page()
        crow = QHBoxLayout()
        crow.addWidget(QLabel("Mouse cursor"))
        self.mode_combo = QComboBox()
        self.mode_combo.addItem("Circle (shows brush size)", "circle")
        self.mode_combo.addItem("Crosshair", "crosshair")
        self.mode_combo.addItem("System default", "default")
        self.mode_combo.addItem("Custom image…", "custom")
        self.mode_combo.setCurrentIndex(max(0, self.mode_combo.findData(cursor.get("mode", "circle"))))
        crow.addWidget(self.mode_combo, 1)
        cv.addLayout(crow)

        frow = QHBoxLayout()
        frow.addWidget(QLabel("Cursor icon"))
        self.custom_edit = QLineEdit(str(cursor.get("custom", "")))
        self.custom_edit.setPlaceholderText("Pick your own cursor image (.png .ico .cur .jpg …)")
        fbrowse = QPushButton("Select icon…")
        fbrowse.clicked.connect(self._browse_cursor)
        frow.addWidget(self.custom_edit, 1)
        frow.addWidget(fbrowse)
        cv.addLayout(frow)

        orow = QHBoxLayout()
        orow.addWidget(QLabel("Circle color"))
        self.circle_color = QColor(cursor.get("color", "#ffffff"))
        self.color_btn = QPushButton()
        self.color_btn.setFixedSize(36, 22)
        self._sync_color_btn()
        self.color_btn.clicked.connect(self._pick_circle_color)
        orow.addWidget(self.color_btn)
        orow.addWidget(QLabel("Outline"))
        self.width_spin = QSpinBox()
        self.width_spin.setRange(1, 6)
        self.width_spin.setValue(int(cursor.get("width", 2)))
        self.width_spin.setToolTip("Circle outline thickness (px)")
        self.width_spin.valueChanged.connect(self._update_preview)
        orow.addWidget(self.width_spin)
        self.dot_check = QCheckBox("Center dot")
        self.dot_check.setChecked(bool(cursor.get("dot", True)))
        self.dot_check.toggled.connect(self._update_preview)
        orow.addWidget(self.dot_check)
        orow.addStretch(1)
        cv.addLayout(orow)

        prow = QHBoxLayout()
        self.preview = QLabel()
        self.preview.setFixedSize(240, 60)
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setStyleSheet("background:#1a1a1c; border:1px solid #3a3a42; border-radius:4px;")
        prow.addWidget(self.preview)
        prow.addStretch(1)
        cv.addLayout(prow)
        cv.addStretch(1)
        return page

    def _build_pen_page(self, cursor: dict) -> QWidget:
        page, pv = self._page()
        self.aa_check = QCheckBox("Antialiasing (smooth stroke edges)")
        self.aa_check.setChecked(bool(cursor.get("antialias", True)))
        pv.addWidget(self.aa_check)
        pv.addWidget(QLabel("Soft ↔ hard brush: use the Hardness slider in the toolbar."))

        pv.addSpacing(10)
        title = QLabel("Pressure curve — pen pressure → stroke width")
        title.setStyleSheet("font-weight: 600;")
        pv.addWidget(title)
        self.curve_edit = PressureCurveEdit(self)
        self.curve_edit.set_curve(cursor.get("pressure_curve") or [list(p) for p in DEFAULT_PRESSURE_CURVE])
        self.curve_edit.setFixedSize(300, 220)
        pv.addWidget(self.curve_edit)
        hint = QLabel(
            "Left = how hard you press · bottom = hairline · top = full pen size.\n"
            "Drag points to shape the response, double-click to add, right-click to remove."
        )
        hint.setWordWrap(True)
        pv.addWidget(hint)
        reset_row = QHBoxLayout()
        btn_reset_curve = QPushButton("Reset to default")
        btn_reset_curve.clicked.connect(
            lambda: self.curve_edit.set_curve([list(p) for p in DEFAULT_PRESSURE_CURVE])
        )
        reset_row.addWidget(btn_reset_curve)
        reset_row.addStretch(1)
        pv.addLayout(reset_row)

        pv.addStretch(1)
        return page

    def _build_onion_page(self, cursor: dict, onion_opacity: int = 35) -> QWidget:
        """Dedicated Onion Skinning settings section."""
        page, ov = self._page()
        title = QLabel("Ghost visibility")
        title.setStyleSheet("font-weight: 600;")
        ov.addWidget(title)
        srow = QHBoxLayout()
        self.onion_vis_slider = QSlider(Qt.Orientation.Horizontal)
        self.onion_vis_slider.setRange(5, 100)
        self.onion_vis_slider.setValue(int(min(max(int(onion_opacity), 5), 100)))
        self.onion_vis_label = QLabel(f"{self.onion_vis_slider.value()}%")
        self.onion_vis_label.setFixedWidth(38)
        self.onion_vis_slider.valueChanged.connect(
            lambda v: self.onion_vis_label.setText(f"{v}%")
        )
        srow.addWidget(self.onion_vis_slider, 1)
        srow.addWidget(self.onion_vis_label)
        ov.addLayout(srow)
        hint = QLabel(
            "Overall brightness of ghosted drawings. The drawing nearest the "
            "current one is the brightest; older ones fade with distance."
        )
        hint.setWordWrap(True)
        ov.addWidget(hint)

        ov.addSpacing(10)
        onion_lbl = QLabel("Ghost colors")
        onion_lbl.setStyleSheet("font-weight: 600;")
        ov.addWidget(onion_lbl)
        orow = QHBoxLayout()
        self.btn_onion_prev = QPushButton()
        self.btn_onion_prev.setFixedSize(34, 24)
        self.btn_onion_prev.setToolTip("Color for the previous frame's ghost")
        self.btn_onion_prev.clicked.connect(self._pick_onion_prev)
        self.btn_onion_next = QPushButton()
        self.btn_onion_next.setFixedSize(34, 24)
        self.btn_onion_next.setToolTip("Color for the next frame's ghost")
        self.btn_onion_next.clicked.connect(self._pick_onion_next)
        orow.addWidget(QLabel("Previous"))
        orow.addWidget(self.btn_onion_prev)
        orow.addSpacing(14)
        orow.addWidget(QLabel("Next"))
        orow.addWidget(self.btn_onion_next)
        orow.addStretch(1)
        ov.addLayout(orow)
        self._sync_onion_swatches(cursor.get("onion_prev", "#c248ff"), cursor.get("onion_next", "#33ccff"))

        tip = QLabel("Toggle ghosts with the onion button on the toolbar.")
        tip.setWordWrap(True)
        ov.addWidget(tip)
        ov.addStretch(1)
        return page

    def onion_visibility(self) -> int:
        return int(self.onion_vis_slider.value())

    def _sync_onion_swatches(self, prev_hex: str, next_hex: str) -> None:
        self._onion_prev_hex = prev_hex
        self._onion_next_hex = next_hex
        self.btn_onion_prev.setStyleSheet(
            f"background:{prev_hex}; border:1px solid #55555f; border-radius:3px;"
        )
        self.btn_onion_next.setStyleSheet(
            f"background:{next_hex}; border:1px solid #55555f; border-radius:3px;"
        )

    def _pick_onion_prev(self) -> None:
        col = QColorDialog.getColor(QColor(self._onion_prev_hex), self, "Previous frame ghost color")
        if col.isValid():
            self._sync_onion_swatches(col.name(QColor.NameFormat.HexRgb), self._onion_next_hex)

    def _pick_onion_next(self) -> None:
        col = QColorDialog.getColor(QColor(self._onion_next_hex), self, "Next frame ghost color")
        if col.isValid():
            self._sync_onion_swatches(self._onion_prev_hex, col.name(QColor.NameFormat.HexRgb))

    def onion_colors(self) -> tuple[str, str]:
        return (self._onion_prev_hex, self._onion_next_hex)

    def pressure_curve(self) -> list[list[float]]:
        return normalize_pressure_curve(self.curve_edit.points)

    def _build_shortcuts_page(self, current: dict[str, str]) -> QWidget:
        page, sv = self._page()
        hint = QLabel("Click a shortcut and press the keys you want.")
        hint.setWordWrap(True)
        sv.addWidget(hint)
        table = QTableWidget(len(ACTION_LABELS), 2)
        table.setHorizontalHeaderLabels(["Action", "Shortcut"])
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self._edits: dict[str, QKeySequenceEdit] = {}
        for row, key in enumerate(ACTION_LABELS):
            name = QTableWidgetItem(ACTION_LABELS[key])
            name.setFlags(Qt.ItemFlag.ItemIsEnabled)
            table.setItem(row, 0, name)
            edit = QKeySequenceEdit()
            seq = current.get(key, DEFAULT_SHORTCUTS.get(key, ""))
            if seq:
                edit.setKeySequence(QKeySequence(seq))
            table.setCellWidget(row, 1, edit)
            self._edits[key] = edit
        sv.addWidget(table, 1)
        reset_row = QHBoxLayout()
        restore = QPushButton("Restore defaults")
        restore.clicked.connect(self._shortcut_defaults)
        reset_row.addWidget(restore)
        reset_row.addStretch(1)
        sv.addLayout(reset_row)
        return page

    # -- Behavior -----------------------------------------------------------

    def _sync_color_btn(self) -> None:
        self.color_btn.setStyleSheet(
            f"background: {self.circle_color.name()}; border: 1px solid #888; border-radius: 3px;"
        )

    def _pick_circle_color(self) -> None:
        c = QColorDialog.getColor(self.circle_color, self, "Circle color")
        if c.isValid():
            self.circle_color = c
            self._sync_color_btn()
            self._update_preview()

    def _browse_cursor(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select cursor image",
            self.custom_edit.text(),
            "Images (*.png *.jpg *.jpeg *.bmp *.gif *.ico *.cur *.ani);;All files (*.*)",
        )
        if path:
            self.custom_edit.setText(path)

    def _on_mode_changed(self) -> None:
        mode = self.mode_combo.currentData()
        self.custom_edit.setEnabled(mode == "custom")
        for w in (self.color_btn, self.width_spin, self.dot_check):
            w.setEnabled(mode == "circle")
        self._update_preview()

    def _update_preview(self) -> None:
        mode = self.mode_combo.currentData()
        pm = QPixmap(self.preview.size())
        pm.fill(QColor("#1a1a1c"))
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx, cy = pm.width() // 2, pm.height() // 2
        if mode == "circle":
            cur = make_circle_cursor_pixmap(
                30, self.circle_color, int(self.width_spin.value()), bool(self.dot_check.isChecked())
            )
            p.drawPixmap(cx - cur.width() // 2, cy - cur.height() // 2, cur)
        elif mode == "crosshair":
            p.setPen(QPen(self.circle_color, 1))
            p.drawLine(cx - 12, cy, cx + 12, cy)
            p.drawLine(cx, cy - 12, cx, cy + 12)
        elif mode == "custom":
            img = QPixmap(self.custom_edit.text()) if self.custom_edit.text().strip() else QPixmap()
            if not img.isNull():
                if img.width() > 40 or img.height() > 40:
                    img = img.scaled(
                        40, 40, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                    )
                p.drawPixmap(cx - img.width() // 2, cy - img.height() // 2, img)
            else:
                p.setPen(QColor("#888888"))
                p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "No image selected")
        else:
            p.setPen(QColor("#888888"))
            p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "System arrow")
        p.end()
        self.preview.setPixmap(pm)

    def _browse(self) -> None:
        """Opens folder picker dialog to select custom autosave folder."""
        d = QFileDialog.getExistingDirectory(self, "Autosave folder", self.path_edit.text())
        if d:
            self.path_edit.setText(d)

    def _use_default(self) -> None:
        """Resets the path input to default Documents/InkIt/Autosave folder."""
        self.path_edit.setText(str(self._default))

    def _delete_notes(self) -> None:
        """Deletes all autosave files (*_autosave.inkit / .json) in the selected directory."""
        folder = Path(self.path_edit.text().strip() or self._default)
        if QMessageBox.question(
            self,
            "Delete autosave notes",
            f"Delete all autosave files in:\n{folder}",
        ) != QMessageBox.StandardButton.Yes:
            return
        n = 0
        if folder.is_dir():
            for f in folder.glob("*"):
                if f.is_file() and is_autosave_name(f):
                    f.unlink()
                    n += 1
        self.deleted = True
        QMessageBox.information(self, "Autosave", f"Deleted {n} autosave file(s).")

    def _shortcut_defaults(self) -> None:
        for key, edit in self._edits.items():
            edit.setKeySequence(QKeySequence(DEFAULT_SHORTCUTS.get(key, "")))

    def chosen_dir(self) -> str:
        return self.path_edit.text().strip()

    def cursor_settings(self) -> dict:
        return {
            "mode": str(self.mode_combo.currentData()),
            "custom": self.custom_edit.text().strip(),
            "color": self.circle_color.name(QColor.NameFormat.HexRgb),
            "width": int(self.width_spin.value()),
            "dot": bool(self.dot_check.isChecked()),
        }

    def antialias_enabled(self) -> bool:
        return bool(self.aa_check.isChecked())

    def shortcuts_result(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for key, edit in self._edits.items():
            out[key] = edit.keySequence().toString(QKeySequence.SequenceFormat.NativeText)
        return out


# ---------------------------------------------------------------------------
# [WIDGET] ClickableLabel: Clickable Time / Frame Mode Toggle Label
# ---------------------------------------------------------------------------
class ClickableLabel(QLabel):
    """A QLabel that emits a clicked signal on left click and displays a pointing hand cursor."""
    clicked = Signal()

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(ev)


# ---------------------------------------------------------------------------
# [WIDGET] BoxSlider: minimalist label+track+value slider; click/drag to change
# ---------------------------------------------------------------------------

def _paint_hardness_glyph(p: QPainter, cx: float, cy: float, r: float) -> None:
    """Two half circles: crisp right edge, feathered/blurred left edge."""
    solid = QColor("#e8eaf0")
    # right half — hard edge
    p.save()
    p.setClipRect(QRectF(cx, cy - r - 1.0, r + 1.0, 2.0 * r + 2.0))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(solid)
    p.drawEllipse(QPointF(cx, cy), r, r)
    p.restore()
    # left half — soft fade outwards (blurred edge)
    grad = QRadialGradient(cx, cy, r)
    grad.setColorAt(0.0, solid)
    grad.setColorAt(0.55, solid)
    grad.setColorAt(1.0, QColor(solid.red(), solid.green(), solid.blue(), 0))
    p.save()
    p.setClipRect(QRectF(cx - r - 1.0, cy - r - 1.0, r + 1.0, 2.0 * r + 2.0))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(grad)
    p.drawEllipse(QPointF(cx, cy), r, r)
    p.restore()


def _paint_opacity_glyph(p: QPainter, cx: float, cy: float) -> None:
    """Two circles stacked diagonally: full-color one over a 30%-alpha twin."""
    base = QColor("#e8eaf0")
    under = QColor(base.red(), base.green(), base.blue(), int(255 * 0.3))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(under)
    p.drawEllipse(QPointF(cx - 3.0, cy + 3.0), 6.0, 6.0)
    p.setBrush(base)
    p.drawEllipse(QPointF(cx + 3.0, cy - 3.0), 6.0, 6.0)


def _paint_clip_glyph(p: QPainter, cx: float, cy: float) -> None:
    """Single film negatives stacked diagonally: top fully visible, bottom 30%."""
    base = QColor("#e8eaf0")
    hole = QColor(17, 17, 20)
    for off, alpha in ((3.0, int(255 * 0.3)), (-3.0, 255)):
        col = QColor(base.red(), base.green(), base.blue(), alpha)
        p.save()
        p.translate(cx - off, cy + off)
        p.rotate(-14.0)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawRoundedRect(QRectF(-7.0, -4.5, 14.0, 9.0), 1.5, 1.5)
        p.setBrush(hole)
        for hx in (-4.4, 0.0, 4.4):
            p.drawEllipse(QPointF(hx, -3.0), 1.05, 1.05)
            p.drawEllipse(QPointF(hx, 3.0), 1.05, 1.05)
        p.restore()


def _paint_notes_glyph(p: QPainter, cx: float, cy: float) -> None:
    """Two wavy note lines: top fully visible, bottom 30%."""
    base = QColor("#e8eaf0")
    for off, alpha in ((-3.5, 255), (3.5, int(255 * 0.3))):
        col = QColor(base.red(), base.green(), base.blue(), alpha)
        pen = QPen(col, 1.8)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        pts = QPolygonF()
        for i in range(25):
            t = i / 24.0
            pts.append(
                QPointF(cx - 7.0 + 14.0 * t, cy + off + 2.2 * math.sin(4.0 * math.pi * t))
            )
        p.drawPolyline(pts)


def _paint_lazy_glyph(p: QPainter, cx: float, cy: float) -> None:
    """Lazy mouse: a smooth drawn line that trails a small cursor head, with the
    gap between them showing the stabilization lag."""
    base = QColor("#e8eaf0")
    pen = QPen(base, 2.0)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    # trailing smooth stroke that lags behind the head
    pts = QPolygonF()
    for i in range(21):
        t = i / 20.0
        x = cx - 8.0 + 15.0 * t
        y = cy + 1.2 * math.sin(2.2 * math.pi * t) - 3.0
        pts.append(QPointF(x, y))
    p.drawPolyline(pts)
    # cursor head (a small offset dot = the live pointer)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(base)
    p.drawEllipse(QPointF(cx + 7.0, cy + 2.0), 2.6, 2.6)


class BoxSlider(QWidget):
    """Minimalist slider row: [glyph or title] [thin track] [value]."""
    valueChanged = Signal(int)

    def __init__(self, title: str, minimum: int, maximum: int, value: int, suffix: str = "%", parent=None, icon: str | None = None) -> None:
        super().__init__(parent)
        self.title = title
        self.suffix = suffix
        self.icon_kind = icon
        self._icon_pm = QPixmap()
        if icon:
            f = ICONS_DIR / f"slider_{icon}.png"
            try:
                if f.is_file():
                    self._icon_pm.load(str(f))
            except Exception:
                self._icon_pm = QPixmap()
        self.minimum = int(minimum)
        self.maximum = int(maximum)
        self._value = min(max(int(value), self.minimum), self.maximum)
        self._drag = False
        fm = self.fontMetrics()
        val_w = max(
            fm.horizontalAdvance(f"{self.minimum}{suffix}"),
            fm.horizontalAdvance(f"{self.maximum}{suffix}"),
        )
        self._label_w = 36 if icon else fm.horizontalAdvance(title)
        self._val_w = val_w
        # Value-only control (no track): [glyph/title] [value%]
        self.setFixedSize(
            int(8 + self._label_w + 6 + val_w + 8),
            36 if icon else 24,
        )
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._press_x = 0.0
        self._press_frac = 0.0
        self._press_value = 0
        self._moved = False
        self._edit = QLineEdit(self)
        self._edit.setValidator(QIntValidator(self.minimum, self.maximum, self))
        self._edit.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._edit.setStyleSheet(
            "QLineEdit { background:#1e1e22; color:white; border:1px solid #5285a6;"
            " border-radius:5px; font-weight:bold; padding:0 4px; }"
        )
        self._edit.hide()
        self._edit.returnPressed.connect(self._commit_edit)
        self._edit.editingFinished.connect(self._commit_edit)
        self._edit.installEventFilter(self)
        self.setCursor(Qt.CursorShape.SizeHorCursor)

    def begin_edit(self) -> None:
        """Inline typing of the value (click without dragging)."""
        x = 8.0 + float(self._label_w) + 2.0
        self._edit.setGeometry(int(x), 2, int(self.width() - x - 4), self.height() - 4)
        self._edit.setText(str(self._value))
        self._edit.show()
        self._edit.setFocus(Qt.FocusReason.MouseFocusReason)
        self._edit.selectAll()

    def _commit_edit(self) -> None:
        if not self._edit.isVisible():
            return
        txt = self._edit.text().strip()
        self._edit.hide()
        if txt and txt not in ("-", "+"):
            try:
                self.setValue(int(txt))
            except ValueError:
                pass

    def eventFilter(self, obj, ev) -> bool:
        if obj is self._edit and ev.type() == QEvent.Type.KeyPress and ev.key() == Qt.Key.Key_Escape:
            self._edit.blockSignals(True)
            self._edit.hide()
            self._edit.blockSignals(False)
            return True
        return super().eventFilter(obj, ev)

    def _label(self) -> str:
        return f"{self.title} {self._value}{self.suffix}"

    def _frac(self) -> float:
        span = max(1, self.maximum - self.minimum)
        return (self._value - self.minimum) / span

    def _label_value(self) -> str:
        return f"{self._value}{self.suffix}"

    def _draw_hardness_icon(self, p: QPainter, cx: float, cy: float, r: float) -> None:
        _paint_hardness_glyph(p, cx, cy, r)

    def _draw_opacity_icon(self, p: QPainter, cx: float, cy: float) -> None:
        _paint_opacity_glyph(p, cx, cy)

    def _draw_clip_icon(self, p: QPainter, cx: float, cy: float) -> None:
        _paint_clip_glyph(p, cx, cy)

    def _draw_notes_icon(self, p: QPainter, cx: float, cy: float) -> None:
        _paint_notes_glyph(p, cx, cy)

    def _draw_lazy_icon(self, p: QPainter, cx: float, cy: float) -> None:
        _paint_lazy_glyph(p, cx, cy)

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        h = float(self.height())
        cy = h / 2.0
        x = 8.0
        # leading label: user png override, glyph, or plain title
        if self.icon_kind and not self._icon_pm.isNull():
            p.drawPixmap(
                QRectF(x, cy - 18.0, 36.0, 36.0),
                self._icon_pm,
                QRectF(self._icon_pm.rect()),
            )
        elif self.icon_kind == "hardness":
            self._draw_hardness_icon(p, x + 18.0, cy, 16.0)
        elif self.icon_kind in ("opacity", "clip", "notes", "lazy"):
            p.save()
            p.translate(x + 18.0, cy)
            p.scale(2.0, 2.0)
            {
                "opacity": self._draw_opacity_icon,
                "clip": self._draw_clip_icon,
                "notes": self._draw_notes_icon,
                "lazy": self._draw_lazy_icon,
            }[self.icon_kind](p, 0.0, 0.0)
            p.restore()
        else:
            p.setPen(QColor("#d6d9e0"))
            p.drawText(
                QRectF(x, 0.0, float(self._label_w), h),
                int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                self.title,
            )
        # trailing value only — the slider track/fill was removed
        val = self._label_value()
        vx = float(self.width()) - 8.0 - float(self._val_w)
        p.setPen(QColor("#eef0f5"))
        p.drawText(
            QRectF(vx, 0.0, float(self._val_w), h),
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight),
            val,
        )

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self._drag = True
            self._moved = False
            self._press_x = ev.position().x()
            self._press_value = self._value
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:
        if self._drag:
            dx = ev.position().x() - self._press_x
            if abs(dx) >= 3:
                self._moved = True
            if self._moved:
                # Relative drag: full range over ~150 px; Ctrl = 1/8 fine-tune speed.
                speed = 8.0 if (ev.modifiers() & Qt.KeyboardModifier.ControlModifier) else 1.0
                span = max(1, self.maximum - self.minimum)
                self.setValue(int(round(self._press_value + dx / 150.0 * span / speed)))
            ev.accept()
            return
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev) -> None:
        if self._drag:
            self._drag = False
            if not self._moved:
                self.begin_edit()
            ev.accept()
            return
        super().mouseReleaseEvent(ev)

    def wheelEvent(self, ev) -> None:
        d = ev.angleDelta().y()
        if d:
            self.setValue(self._value + (1 if d > 0 else -1))
            ev.accept()
            return
        super().wheelEvent(ev)

    def value(self) -> int:
        return self._value

    def setValue(self, v: int) -> None:
        v = min(max(int(v), self.minimum), self.maximum)
        if v == self._value:
            return
        self._value = v
        self.update()
        self.valueChanged.emit(v)


class ToolButton(QWidget):
    """
    Combined pen/eraser control, slightly larger than the other boxes.
    - Click: toggles pen <-> eraser
    - Click-drag horizontally: adjusts the active tool's size (fill follows)
    - Ctrl-drag: fine adjustment (1/8 sensitivity)
    - Wheel over it: size +/- 1
    """

    toolToggled = Signal()
    sizeDragged = Signal(int)

    def __init__(self, minimum: int = 1, maximum: int = 80, value: int = 6, parent=None) -> None:
        super().__init__(parent)
        self.minimum = int(minimum)
        self.maximum = int(maximum)
        self._value = min(max(int(value), self.minimum), self.maximum)
        self.tool = "pen"
        self._press_pos = None
        self._last_x = 0.0
        self._accum = 0.0
        self._moved = False
        fm = self.fontMetrics()
        num_w = max(fm.horizontalAdvance(str(self.maximum)), fm.horizontalAdvance(str(self.minimum)))
        self.setFixedSize(int(num_w) + 48, 34)  # a bit bigger than the other boxes
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        # User-supplied pen.png (icons folder) replaces the built-in pencil glyph
        self._user_pen_pm: QPixmap | None = None
        upen = ICONS_DIR / "pen.png"
        if upen.is_file():
            self._user_pen_pm = QPixmap(str(upen))

    # -- public API ---------------------------------------------------------
    def setTool(self, tool: str) -> None:
        if tool in ("pen", "eraser") and tool != self.tool:
            self.tool = tool
            self.update()

    def value(self) -> int:
        return self._value

    def setValue(self, v: int) -> None:
        v = min(max(int(v), self.minimum), self.maximum)
        if v == self._value:
            return
        self._value = v
        self.update()
        self.sizeDragged.emit(v)

    # -- painting -----------------------------------------------------------
    def _label(self) -> str:
        return f"{'Pen' if self.tool == 'pen' else 'Eraser'} {self._value}"

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        body = QPainterPath()
        body.addRoundedRect(r, 5.0, 5.0)  # same rounding as the eyedropper button
        # Solid tool color; size fill is two shades darker so the level reads
        if self.tool == "pen":
            base, fill = QColor("#3d5afe"), QColor("#2a3ec4")
        else:
            base, fill = QColor("#ff9f43"), QColor("#c97a1e")
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(base)
        p.drawPath(body)
        span = max(1, self.maximum - self.minimum)
        fw = ((self._value - self.minimum) / span) * (self.width() - 2)
        if fw > 0.5:
            p.save()
            p.setClipRect(QRectF(1, 1, fw, self.height() - 2))
            p.setBrush(fill)
            p.drawPath(body)
            p.restore()
        f = self.font()
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor("#ffffff"))
        # Tool glyph on the left (user png wins), plain size number on the right
        if self.tool == "pen" and self._user_pen_pm is not None and not self._user_pen_pm.isNull():
            pm = self._user_pen_pm
            side = 22.0
            p.drawPixmap(QRectF(17.0 - side / 2.0, self.height() / 2.0 - side / 2.0, side, side).toRect(), pm)
        else:
            self._draw_tool_icon(p, 17.0, self.height() / 2.0)
        num = str(self._value)
        nw = p.fontMetrics().horizontalAdvance(num)
        p.drawText(
            QRectF(float(self.width()) - 12.0 - nw, 0.0, float(nw), float(self.height())),
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
            num,
        )

    def _draw_tool_icon(self, p: QPainter, cx: float, cy: float) -> None:
        """Small white vector glyph for the active tool (pencil / eraser)."""
        pen = QPen(QColor("#ffffff"), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.save()
        p.translate(cx, cy)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        if self.tool == "pen":
            p.rotate(45.0)
            p.drawRoundedRect(QRectF(-2.8, -10.0, 5.6, 14.0), 1.5, 1.5)
            p.setBrush(QColor("#ffffff"))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawPolygon(QPolygonF([QPointF(-2.8, 4.0), QPointF(2.8, 4.0), QPointF(0.0, 9.5)]))
        else:
            p.rotate(-40.0)
            p.drawRoundedRect(QRectF(-7.0, -4.5, 14.0, 9.0), 2.0, 2.0)
            p.drawLine(QPointF(-7.0, -1.0), QPointF(7.0, -1.0))
            thin = QPen(QColor("#ffffff"), 1.1)
            thin.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(thin)
            p.drawLine(QPointF(-8.5, 8.0), QPointF(8.5, 8.0))
        p.restore()

    # -- mouse ---------------------------------------------------------------
    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self._press_pos = ev.position()
            self._last_x = ev.position().x()
            self._accum = 0.0
            self._moved = False
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:
        if self._press_pos is not None:
            d = ev.position() - self._press_pos
            if not self._moved and (abs(d.x()) > 4 or abs(d.y()) > 4):
                self._moved = True
            if self._moved:
                # Relative drag: value keeps moving from where it started,
                # so clicking anywhere never jumps the size. Ctrl = 1/8 speed.
                px2unit = (self.maximum - self.minimum) / max(1.0, self.width() - 16.0)
                rate = px2unit / 8.0 if (ev.modifiers() & Qt.KeyboardModifier.ControlModifier) else px2unit
                self._accum += (ev.position().x() - self._last_x) * rate
                self._last_x = ev.position().x()
                new_v = min(max(int(round(self._value + self._accum)), self.minimum), self.maximum)
                if new_v != self._value:
                    self._accum -= new_v - self._value  # consume applied delta, no dead zone
                    self.setValue(new_v)
            ev.accept()
            return
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton and self._press_pos is not None:
            was_drag = self._moved
            self._press_pos = None
            self._moved = False
            if not was_drag:
                self.toolToggled.emit()
            ev.accept()
            return
        super().mouseReleaseEvent(ev)

    def wheelEvent(self, ev) -> None:
        d = ev.angleDelta().y()
        if d:
            self.setValue(self._value + (1 if d > 0 else -1))
            ev.accept()
            return
        super().wheelEvent(ev)


class OnionButton(QWidget):
    """
    Onion skin control acting like the Pen slider:
    - Click: toggles onion skin on/off
    - Click-drag horizontally: adjusts ghost visibility % (fill follows)
    - Ctrl-drag: fine adjustment (1/8 sensitivity)
    - Wheel over it: ±1%
    """

    toggled = Signal(bool)          # onion on/off after a click
    opacityChanged = Signal(int)    # ghost visibility percent

    def __init__(self, value: int = 35, radius: int = 0, parent=None) -> None:
        super().__init__(parent)
        self.minimum = 5
        self.maximum = 100
        self._value = min(max(int(value), self.minimum), self.maximum)
        self.radius = max(0, int(radius))
        self.on = False
        self._press_pos = None
        self._last_x = 0.0
        self._accum = 0.0
        self._moved = False
        self.setFixedSize(48, 30)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    # -- public API ---------------------------------------------------------
    def value(self) -> int:
        return self._value

    def setValue(self, v: int) -> None:
        v = min(max(int(v), self.minimum), self.maximum)
        if v == self._value:
            return
        self._value = v
        self.update()
        self.opacityChanged.emit(v)

    def setOn(self, on: bool) -> None:
        if bool(on) != self.on:
            self.on = bool(on)
            self.update()
            self.toggled.emit(self.on)

    # -- painting -----------------------------------------------------------
    def _label(self) -> str:
        return f"Onion {self._value}%" if self.on else "Onion"

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        if self.on:
            base, fill = QColor("#8e44ad"), QColor("#6c2fa0")
        else:
            base, fill = QColor("#4a4a55"), QColor("#3a3a44")
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(base)

        def paint_body() -> None:
            if self.radius > 0:
                path = QPainterPath()
                path.addRoundedRect(r, float(self.radius), float(self.radius))
                p.drawPath(path)
            else:
                p.drawRect(r)

        paint_body()
        span = max(1, self.maximum - self.minimum)
        fw = ((self._value - self.minimum) / span) * (self.width() - 2)
        if fw > 0.5:
            p.save()
            p.setClipRect(QRectF(1, 1, fw, self.height() - 2))
            p.setBrush(fill)
            paint_body()
            p.restore()
        # Onion skinning icon (centered) instead of text; fill bar still shows %
        col = QColor("#eeeeee")
        side_a = QColor("#c248ff") if self.on else QColor("#8a8a95")
        side_b = QColor("#33ccff") if self.on else QColor("#8a8a95")
        p.save()
        s = min(self.width() / 44.0, self.height() / 33.0)
        p.translate((self.width() - 32 * s) / 2.0, (self.height() - 32 * s) / 2.0)
        p.scale(s, s)
        p.setPen(QPen(side_a, 2))
        p.drawRect(QRectF(2, 11, 9, 12))
        p.setPen(QPen(side_b, 2))
        p.drawRect(QRectF(21, 11, 9, 12))
        p.setPen(QPen(col, 2.4))
        p.drawRect(QRectF(9, 6, 14, 20))
        p.restore()
        p.end()

    # -- mouse ---------------------------------------------------------------
    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self._press_pos = ev.position()
            self._last_x = ev.position().x()
            self._accum = 0.0
            self._moved = False
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:
        if self._press_pos is not None:
            if not self.on:
                # onion off: click still toggles on release, but sliding does nothing
                ev.accept()
                return
            d = ev.position() - self._press_pos
            if not self._moved and (abs(d.x()) > 4 or abs(d.y()) > 4):
                self._moved = True
            if self._moved:
                px2unit = (self.maximum - self.minimum) / max(1.0, self.width() - 16.0)
                rate = px2unit / 8.0 if (ev.modifiers() & Qt.KeyboardModifier.ControlModifier) else px2unit
                self._accum += (ev.position().x() - self._last_x) * rate
                self._last_x = ev.position().x()
                new_v = min(max(int(round(self._value + self._accum)), self.minimum), self.maximum)
                if new_v != self._value:
                    self._accum -= new_v - self._value
                    self.setValue(new_v)
            ev.accept()
            return
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton and self._press_pos is not None:
            was_drag = self._moved
            self._press_pos = None
            self._moved = False
            if not was_drag:
                self.setOn(not self.on)
            ev.accept()
            return
        super().mouseReleaseEvent(ev)

    def wheelEvent(self, ev) -> None:
        if not self.on:
            ev.accept()
            return
        d = ev.angleDelta().y()
        if d:
            self.setValue(self._value + (1 if d > 0 else -1))
            ev.accept()
            return
        super().wheelEvent(ev)


# ===========================================================================
# 5. VECTOR ICONS & GRAPHICS HELPERS
# ===========================================================================

# ---------------------------------------------------------------------------
# [WIDGET] VolumeButton: audio toggle whose blue fill tracks the volume level
# ---------------------------------------------------------------------------
class ColorSwatch(QPushButton):
    """Fixed toolbar color slot: click applies the color, double-click assigns it."""

    assigned = Signal(int)

    def __init__(self, index: int, parent=None) -> None:
        super().__init__(parent)
        self.index = int(index)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseDoubleClickEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self.assigned.emit(self.index)
            ev.accept()
        else:
            super().mouseDoubleClickEvent(ev)


class ValueBox(QWidget):
    """Compact inline −/+ value box, 0-10 range (user-chosen toolbar design)."""

    valueChanged = Signal(int)

    def __init__(self, initial: int = 0, minimum: int = 0, maximum: int = 10, parent=None) -> None:
        super().__init__(parent)
        self._min = int(minimum)
        self._max = int(maximum)
        self._value = min(max(int(initial), self._min), self._max)
        # QWidget subclasses skip QSS backgrounds/borders without this flag
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        self.setStyleSheet(
            "ValueBox { background-color:#2b2b2b; border:1px solid #4a4a4a;"
            " border-radius:6px; }"
        )

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self.minus_btn = QPushButton("−")
        self.plus_btn = QPushButton("+")
        self.display = QLabel(str(self._value))
        self.display.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.display.setFixedWidth(18)
        self.display.setStyleSheet(
            "color:white; font-size:12px; font-weight:bold; background:transparent;"
        )

        for b in (self.minus_btn, self.plus_btn):
            b.setFixedSize(17, 28)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(
                "QPushButton { background-color:transparent; color:#ccc; border:none;"
                " padding:0; font-size:11px; }"
                "QPushButton:hover { background-color:#3c3c3c; }"
                "QPushButton:pressed { background-color:#5285a6; color:white; }"
            )

        lay.addWidget(self.minus_btn)
        lay.addWidget(self.display)
        lay.addWidget(self.plus_btn)
        self.setFixedSize(52, 30)

        self.minus_btn.clicked.connect(self.decrement)
        self.plus_btn.clicked.connect(self.increment)
        self._refresh_button_states()

    def value(self) -> int:
        return self._value

    def setValue(self, v: int) -> None:
        v = max(self._min, min(self._max, int(v)))
        if v != self._value:
            self._value = v
            self.display.setText(str(v))
            self.valueChanged.emit(v)
        self._refresh_button_states()

    def increment(self) -> None:
        self.setValue(self._value + 1)

    def decrement(self) -> None:
        self.setValue(self._value - 1)

    def _refresh_button_states(self) -> None:
        self.plus_btn.setEnabled(self._value < self._max)
        self.minus_btn.setEnabled(self._value > self._min)


class FrameNumberBox(QWidget):
    """
    Drag-to-edit frame number field (note From / To frames), styled like ValueBox and
    driven like BoxSlider's relative drag:
      * click (no drag)  -> type a value inline, Enter/focus-out commits, Esc cancels
      * click-drag left/right -> scrub the value (Shift = x10, Ctrl = fine)
      * mouse wheel -> +/- 1
    """

    valueChanged = Signal(int)

    PX_PER_STEP = 4.0

    def __init__(self, caption: str = "Start", value: int = 0, minimum: int = -999999, maximum: int = 9999999, parent=None) -> None:
        super().__init__(parent)
        self._min = int(minimum)
        self._max = int(maximum)
        self._value = min(max(int(value), self._min), self._max)
        self.caption = caption
        self._drag = False
        self._moved = False
        self._press_x = 0.0
        self._press_value = self._value
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            "FrameNumberBox { background-color:#2b2b2b; border:1px solid #4a4a4a;"
            " border-radius:6px; }"
            "FrameNumberBox:hover { border-color:#5285a6; }"
        )
        self.setCursor(Qt.CursorShape.SizeHorCursor)
        self.setFixedSize(92, 30)
        self._edit = QLineEdit(self)
        self._edit.setValidator(QIntValidator(self._min, self._max, self))
        self._edit.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._edit.setStyleSheet(
            "QLineEdit { background:#1e1e22; color:white; border:1px solid #5285a6;"
            " border-radius:5px; font-size:12px; font-weight:bold; padding:0 6px; }"
        )
        self._edit.hide()
        self._edit.returnPressed.connect(self._commit_edit)
        self._edit.editingFinished.connect(self._commit_edit)
        self._edit.installEventFilter(self)

    def value(self) -> int:
        return self._value

    def setValue(self, v: int, emit: bool = True) -> None:
        v = min(max(int(v), self._min), self._max)
        if v == self._value:
            return
        self._value = v
        self.update()
        if emit:
            self.valueChanged.emit(v)

    # -- inline typing -----------------------------------------------------
    def begin_edit(self) -> None:
        self._edit.setGeometry(self.rect().adjusted(1, 1, -1, -1))
        self._edit.setText(str(self._value))
        self._edit.show()
        self._edit.setFocus(Qt.FocusReason.MouseFocusReason)
        self._edit.selectAll()

    def _commit_edit(self) -> None:
        if not self._edit.isVisible():
            return
        txt = self._edit.text().strip()
        self._edit.hide()
        if txt and txt not in ("-", "+"):
            try:
                self.setValue(int(txt))
            except ValueError:
                pass

    def eventFilter(self, obj, ev) -> bool:
        if obj is self._edit and ev.type() == QEvent.Type.KeyPress and ev.key() == Qt.Key.Key_Escape:
            self._edit.blockSignals(True)
            self._edit.hide()
            self._edit.blockSignals(False)
            return True
        return super().eventFilter(obj, ev)

    # -- drag scrubbing ------------------------------------------------------
    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self._drag = True
            self._moved = False
            self._press_x = ev.position().x()
            self._press_value = self._value
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:
        if self._drag:
            dx = ev.position().x() - self._press_x
            if abs(dx) >= 3:
                self._moved = True
            if self._moved:
                mods = ev.modifiers()
                step = self.PX_PER_STEP
                if mods & Qt.KeyboardModifier.ControlModifier:
                    step *= 4.0
                mult = 10 if (mods & Qt.KeyboardModifier.ShiftModifier) else 1
                self.setValue(self._press_value + int(dx / step) * mult)
            ev.accept()
            return
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev) -> None:
        if self._drag and ev.button() == Qt.MouseButton.LeftButton:
            self._drag = False
            if not self._moved:
                self.begin_edit()
            ev.accept()
            return
        super().mouseReleaseEvent(ev)

    def wheelEvent(self, ev) -> None:
        d = ev.angleDelta().y()
        if d:
            self.setValue(self._value + (1 if d > 0 else -1))
            ev.accept()
            return
        super().wheelEvent(ev)

    def paintEvent(self, ev) -> None:
        super().paintEvent(ev)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(8, 0, -8, 0)
        f = p.font()
        f.setPointSizeF(max(7.0, f.pointSizeF() - 1.0))
        p.setFont(f)
        p.setPen(QColor("#8a8a95"))
        p.drawText(r, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), self.caption)
        f.setBold(True)
        f.setPointSizeF(f.pointSizeF() + 1.0)
        p.setFont(f)
        p.setPen(QColor("#ffffff"))
        p.drawText(r, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight), str(self._value))
        p.end()


class NoteDialog(QDialog):
    """Typed review note editor: frame range (in displayed frame numbers) + text."""

    def __init__(self, parent, first: int, last: int, start: int, end: int, text: str = "", title: str = "Review note") -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(420)
        lay = QVBoxLayout(self)
        row = QHBoxLayout()
        # Same click-to-type / drag-to-scrub control as the other frame-number fields
        self.sp_start = FrameNumberBox("From", int(start), int(first), int(last))
        self.sp_end = FrameNumberBox("To", int(end), int(first), int(last))
        for sp in (self.sp_start, self.sp_end):
            sp.setFixedSize(110, 30)
            sp.setToolTip("Frame number — click to type, drag left/right to scrub (Shift ×10)")
        row.addWidget(self.sp_start)
        row.addWidget(self.sp_end)
        row.addStretch(1)
        lay.addLayout(row)
        self.edit = QPlainTextEdit()
        self.edit.setPlainText(text)
        self.edit.setPlaceholderText("e.g. hold this pose 2 more frames, softer ease into the contact…")
        self.edit.setMinimumHeight(110)
        lay.addWidget(self.edit, 1)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.sp_start.valueChanged.connect(lambda v: self.sp_end.setValue(max(self.sp_end.value(), v)))
        self.sp_end.valueChanged.connect(lambda v: self.sp_start.setValue(min(self.sp_start.value(), v)))
        self.edit.setFocus()

    def result_values(self) -> tuple[int, int, str]:
        a, b = int(self.sp_start.value()), int(self.sp_end.value())
        return min(a, b), max(a, b), self.edit.toPlainText().strip()


class VolumeButton(QPushButton):
    """Checked = audio on: the button fills blue from the left proportional to volume."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._volume = 100
        self._hover = False

    def setVolumeLevel(self, v: int) -> None:
        v = min(max(int(v), 0), 100)
        if v != self._volume:
            self._volume = v
            self.update()

    def enterEvent(self, ev) -> None:
        self._hover = True
        self.update()
        super().enterEvent(ev)

    def leaveEvent(self, ev) -> None:
        self._hover = False
        self.update()
        super().leaveEvent(ev)

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        on = self.isChecked()
        p.setPen(QPen(QColor("#3d5afe") if on else QColor("#3a3a42"), 1))
        p.setBrush(QColor("#35353c") if (self._hover and not on) else QColor("#2a2a30"))
        p.drawRoundedRect(r, 4, 4)
        if on and self._volume > 0:
            fw = (self.width() - 2) * (self._volume / 100.0)
            p.save()
            p.setClipRect(QRectF(1, 1, fw, self.height() - 2))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#3d5afe"))
            p.drawRoundedRect(r, 4, 4)
            p.restore()
        if self.icon().isNull():
            return
        ir = QRect(0, 0, self.width(), self.height())
        self.icon().paint(p, ir, Qt.AlignmentFlag.AlignCenter, QIcon.Mode.Normal, QIcon.State.On)


class ScreenColorPicker(QWidget):
    """
    Live screen eyedropper: a transparent topmost overlay keeps the screen
    completely live (video keeps playing, nothing freezes); a crosshair
    pointer with an eyedropper glyph and a sample circle follows the mouse,
    sampling the color under it in real time via GDI GetPixel. Left-click
    picks; right-click or Esc cancels.
    """

    picked = Signal(QColor)
    cancelled = Signal()

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.BlankCursor)
        self._picked = False
        self._geo = QGuiApplication.primaryScreen().virtualGeometry()
        self.setGeometry(self._geo)
        self._cur = QCursor.pos()
        c = self._sample(self._cur)
        self._color = c if c is not None else QColor("#000000")
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._follow)

    # -- live sampling ------------------------------------------------------
    @staticmethod
    def _gdi_pixel(x: float, y: float) -> QColor | None:
        """Reads the physical screen pixel under logical coords; None if unavailable."""
        try:
            user32 = ctypes.windll.user32
            gdi32 = ctypes.windll.gdi32
        except AttributeError:  # non-Windows platform
            return None
        scr = QGuiApplication.screenAt(QPoint(int(x), int(y)))
        dpr = (scr.devicePixelRatio() if scr else None) or 1.0
        hdc = user32.GetDC(0)
        res = gdi32.GetPixel(hdc, int(round(x * dpr)), int(round(y * dpr)))
        user32.ReleaseDC(0, hdc)
        if res == 0xFFFFFFFF:  # CLR_INVALID — outside the visible surface
            return None
        return QColor(res & 0xFF, (res >> 8) & 0xFF, (res >> 16) & 0xFF)

    def _sample(self, gp) -> QColor | None:
        return self._gdi_pixel(gp.x(), gp.y())

    # -- behavior -----------------------------------------------------------
    def pick_global(self, gp=None) -> None:
        """Sample the pixel at global pos (cursor by default) and finish."""
        self._picked = True
        self.picked.emit(self._sample(gp or QCursor.pos()) or self._color)
        self.close()

    def cancel(self) -> None:
        self.close()

    def _follow(self) -> None:
        pos = QCursor.pos()
        c = self._sample(pos)
        changed = pos != self._cur
        if c is not None and c != getattr(self, "_color", None):
            self._color = c
            changed = True
        if changed:
            self._cur = pos
            self.update()

    def showEvent(self, ev) -> None:
        self._timer.start()
        super().showEvent(ev)

    def closeEvent(self, ev) -> None:
        self._timer.stop()
        if not self._picked:
            self.cancelled.emit()
        super().closeEvent(ev)

    def keyPressEvent(self, ev) -> None:
        if ev.key() == Qt.Key.Key_Escape:
            self.close()
            return
        super().keyPressEvent(ev)

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self.pick_global()
        elif ev.button() == Qt.MouseButton.RightButton:
            self.cancel()

    # -- painting -----------------------------------------------------------
    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        g = self.mapFromGlobal(self._cur)
        cur = QPointF(g)
        cx, cy = cur.x(), cur.y()

        def line(a: QPointF, b: QPointF) -> None:
            p.setPen(QPen(QColor(0, 0, 0, 170), 3))
            p.drawLine(a, b)
            p.setPen(QPen(QColor("#ffffff"), 1))
            p.drawLine(a, b)

        # precise-location crosshair with a tiny gap over the exact pixel
        gap, arm = 3.0, 13.0
        line(QPointF(cx - arm, cy), QPointF(cx - gap, cy))
        line(QPointF(cx + gap, cy), QPointF(cx + arm, cy))
        line(QPointF(cx, cy - arm), QPointF(cx, cy - gap))
        line(QPointF(cx, cy + gap), QPointF(cx, cy + arm))

        # eyedropper glyph: tip exactly on the cursor point, body lower-right
        shadow = QPen(QColor(0, 0, 0, 170), 3.4)
        shadow.setCapStyle(Qt.PenCapStyle.RoundCap)
        shadow.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        core = QPen(QColor("#ffffff"), 1.4)
        core.setCapStyle(Qt.PenCapStyle.RoundCap)
        core.setJoinStyle(Qt.PenJoinStyle.RoundJoin)

        def pipette(pen: QPen, fill_tip: bool) -> None:
            p.save()
            p.translate(cx, cy)
            p.rotate(-45.0)  # tip at cursor, body extends to lower-right
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawLine(QPointF(0.0, 6.0), QPointF(0.0, 14.0))    # tube
            p.drawEllipse(QRectF(-2.8, 13.5, 5.6, 5.4))          # bulb
            if fill_tip:
                p.setBrush(QColor("#ffffff"))
                p.setPen(Qt.PenStyle.NoPen)
                p.drawPolygon(
                    QPolygonF([QPointF(0.0, 1.0), QPointF(-1.7, 6.5), QPointF(1.7, 6.5)])
                )
            else:
                p.drawLine(QPointF(-1.7, 6.5), QPointF(1.7, 6.5))
            p.restore()

        pipette(shadow, False)
        pipette(core, True)

        # live sample dot floating above the pointer
        col = self._color
        dot_y = cy - 34.0
        if dot_y < 12.0:
            dot_y = cy + 42.0
        dot = QPointF(cx, dot_y)
        p.setPen(QPen(QColor(0, 0, 0, 150), 1))
        p.setBrush(col)
        p.drawEllipse(dot, 9.5, 9.5)
        p.setPen(QPen(QColor("#ffffff"), 1.5))
        p.drawEllipse(dot, 8.0, 8.0)


def make_nav_icon(direction: str, with_dot: bool = False) -> QIcon:
    """
    Renders custom crisp vector navigation icons:
    - 'prev' + without dot: Step previous frame (<)
    - 'next' + without dot: Step next frame (>)
    - 'prev' + with dot: Jump to previous drawing (|<)
    - 'next' + with dot: Jump to next drawing (>|)
    """
    user = ICONS_DIR / (f"nav_{direction}_dot.png" if with_dot else f"nav_{direction}.png")
    if user.is_file():
        return QIcon(str(user))
    w = 46 if with_dot else 32
    pm = QPixmap(w, 32)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(QColor("#eeeeee"), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    if direction == "prev":
        ox = 12 if with_dot else 0
        cx = 18 + ox
        p.drawLine(QPointF(cx + 5, 9), QPointF(cx - 4, 16))
        p.drawLine(QPointF(cx - 4, 16), QPointF(cx + 5, 23))
        if with_dot:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#ffcc00"))
            p.drawEllipse(QPointF(8, 16), 4.0, 4.0)
    else:
        cx = 14
        p.drawLine(QPointF(cx - 5, 9), QPointF(cx + 4, 16))
        p.drawLine(QPointF(cx + 4, 16), QPointF(cx - 5, 23))
        if with_dot:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#ffcc00"))
            p.drawEllipse(QPointF(w - 8, 16), 4.0, 4.0)
    p.end()
    return QIcon(pm)


def make_tool_icon(kind: str, on: bool = True) -> QIcon:
    """
    Renders procedural icons for toolbar actions:
    - 'eye': Notes visibility toggle (open eye / crossed eye)
    - 'trash': Clear annotations on current frame
    - 'loop': Loop playback toggle (circular arrow / crossed arrow)
    - 'audio': Audio playback toggle (speaker with sound waves / crossed speaker)
     - 'plus': Plus sign (add files to shot list)
     - 'open': Folder (open shot list)
     - 'save': Floppy disk (save shot list)
     - 'x': Crossed lines (delete selected shots)
     - 'zoom': Magnifier with plus (zoom tool toggle)
     - 'pan': Four-way move arrows (pan tool toggle)
     - 'reset': Frame with corner marks (reset zoom & pan)
      - 'picker': Eyedropper (pick pen color)
    """
    user = ICONS_DIR / f"{kind}.png"
    if user.is_file():
        return QIcon(str(user))
    pm = QPixmap(32, 32)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    col = QColor("#eeeeee")
    p.setPen(QPen(col, 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    p.setBrush(Qt.BrushStyle.NoBrush)
    if kind == "eye":
        p.drawEllipse(QRectF(5, 11, 22, 12))
        if on:
            p.setBrush(col)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QRectF(12, 13, 8, 8))
        else:
            p.drawLine(QPointF(7, 24), QPointF(25, 8))
    elif kind == "trash":
        p.drawLine(QPointF(10, 11), QPointF(22, 11))
        p.drawLine(QPointF(13, 8), QPointF(19, 8))
        p.drawRect(QRectF(11, 11, 10, 13))
        p.drawLine(QPointF(14, 14), QPointF(14, 21))
        p.drawLine(QPointF(18, 14), QPointF(18, 21))
    elif kind == "loop":
        p.drawArc(QRectF(7, 8, 18, 16), 40 * 16, 280 * 16)
        if on:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(col)
            p.drawPolygon([QPointF(22, 7), QPointF(28, 11), QPointF(20, 14)])
        else:
            p.drawLine(QPointF(8, 24), QPointF(24, 8))
    elif kind == "audio":
        p.drawPolygon([QPointF(6, 12), QPointF(12, 12), QPointF(18, 7), QPointF(18, 25), QPointF(12, 20), QPointF(6, 20)])
        if on:
            p.drawArc(QRectF(16, 10, 10, 12), -60 * 16, 120 * 16)
            p.drawArc(QRectF(19, 7, 10, 18), -60 * 16, 120 * 16)
        else:
            p.drawLine(QPointF(7, 25), QPointF(25, 7))
    elif kind == "plus":
        p.drawLine(QPointF(16, 8), QPointF(16, 24))
        p.drawLine(QPointF(8, 16), QPointF(24, 16))
    elif kind == "pen":
        p.save()
        p.translate(16, 16)
        p.rotate(-45)
        p.drawRect(QRectF(-3.5, -12, 7, 17))
        p.setBrush(col)
        p.drawPolygon([QPointF(-3.5, 5), QPointF(3.5, 5), QPointF(0, 12.5)])
        p.restore()
    elif kind == "play":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawPolygon([QPointF(12.0, 9.0), QPointF(12.0, 23.0), QPointF(25.0, 16.0)])
    elif kind == "pause":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawRect(QRectF(10.5, 9, 4.2, 14))
        p.drawRect(QRectF(17.3, 9, 4.2, 14))
    elif kind == "open":
        p.drawLine(QPointF(6, 23), QPointF(6, 10))
        p.drawLine(QPointF(6, 10), QPointF(12, 10))
        p.drawLine(QPointF(12, 10), QPointF(14, 12))
        p.drawLine(QPointF(14, 12), QPointF(25, 12))
        p.drawLine(QPointF(25, 12), QPointF(25, 23))
        p.drawLine(QPointF(25, 23), QPointF(6, 23))
    elif kind == "save":
        p.drawRect(QRectF(8, 8, 16, 16))
        p.drawLine(QPointF(11, 8), QPointF(11, 13))
        p.drawLine(QPointF(11, 13), QPointF(21, 13))
        p.drawLine(QPointF(21, 13), QPointF(21, 8))
        p.drawRect(QRectF(12, 17, 8, 7))
    elif kind == "x":
        p.drawLine(QPointF(10, 10), QPointF(22, 22))
        p.drawLine(QPointF(22, 10), QPointF(10, 22))
    elif kind == "view_nav":
        # magnifier with a four-way move arrow: zoom / pan / reset combined
        p.drawEllipse(QRectF(7, 7, 15, 15))
        p.drawLine(QPointF(20, 20), QPointF(26, 26))
        mx, my = 14.5, 14.5
        p.drawLine(QPointF(mx - 5.0, my), QPointF(mx + 5.0, my))
        p.drawLine(QPointF(mx, my - 5.0), QPointF(mx, my + 5.0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawPolygon([QPointF(mx, my - 7.2), QPointF(mx - 2.1, my - 4.6), QPointF(mx + 2.1, my - 4.6)])
        p.drawPolygon([QPointF(mx, my + 7.2), QPointF(mx - 2.1, my + 4.6), QPointF(mx + 2.1, my + 4.6)])
        p.drawPolygon([QPointF(mx - 7.2, my), QPointF(mx - 4.6, my - 2.1), QPointF(mx - 4.6, my + 2.1)])
        p.drawPolygon([QPointF(mx + 7.2, my), QPointF(mx + 4.6, my - 2.1), QPointF(mx + 4.6, my + 2.1)])
    elif kind == "picker":
        # eyedropper: angled tip, body tube, top bulb
        p.drawLine(QPointF(7, 25), QPointF(13, 19))
        p.drawLine(QPointF(5, 22), QPointF(10, 27))
        p.drawLine(QPointF(12, 20), QPointF(21, 11))
        p.drawLine(QPointF(14, 22), QPointF(23, 13))
        p.drawLine(QPointF(21, 11), QPointF(24, 8))
        p.drawLine(QPointF(23, 13), QPointF(26, 10))
        p.setBrush(col)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(25.5, 6.5), 4.0, 4.0)
    elif kind == "onion":
        side_a = QColor("#c248ff") if on else QColor("#777780")
        side_b = QColor("#33ccff") if on else QColor("#777780")
        p.setPen(QPen(side_a, 2))
        p.drawRect(QRectF(2, 11, 9, 12))
        p.setPen(QPen(side_b, 2))
        p.drawRect(QRectF(21, 11, 9, 12))
        p.setPen(QPen(col, 2.4))
        p.drawRect(QRectF(9, 6, 14, 20))
    elif kind == "grid":
        # Thumbnail grid toggle (shot list): 2x2 tiles
        p.drawRect(QRectF(6, 6, 8, 8))
        p.drawRect(QRectF(18, 6, 8, 8))
        if on:
            p.setBrush(col)
        p.drawRect(QRectF(6, 18, 8, 8))
        p.drawRect(QRectF(18, 18, 8, 8))
    elif kind == "overlay":
        # Always-visible overlay layer: three stacked arcs (persistent ink)
        c = col if on else QColor("#9aa0a6")
        p.setBrush(c)
        p.setPen(QPen(c, 2))
        p.drawArc(QRectF(6, 7, 20, 11), 0 * 16, 180 * 16)
        p.drawArc(QRectF(6, 11, 20, 11), 0 * 16, 180 * 16)
        p.drawArc(QRectF(6, 15, 20, 11), 0 * 16, 180 * 16)
    elif kind == "pip":
        p.drawRect(QRectF(4, 6, 24, 18))
        r = QRectF(16, 14, 10, 8)
        p.setBrush(col)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRect(r)
        p.setPen(QPen(QColor("#1a1a1c"), 1.2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRect(r)
    elif kind == "shot_prev":
        # Previous shot: film-strip frame with a left arrow
        p.drawRect(QRectF(8, 7, 10, 18))
        p.drawLine(QPointF(19, 11), QPointF(19, 21))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawPolygon([QPointF(24, 14), QPointF(18, 16), QPointF(24, 18)])
        p.drawRect(QRectF(6, 9, 2, 3))
        p.drawRect(QRectF(6, 15, 2, 3))
        p.drawRect(QRectF(6, 21, 2, 3))
    elif kind == "shot_next":
        # Next shot: film-strip frame with a right arrow
        p.drawRect(QRectF(14, 7, 10, 18))
        p.drawLine(QPointF(13, 11), QPointF(13, 21))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(col)
        p.drawPolygon([QPointF(8, 14), QPointF(14, 16), QPointF(8, 18)])
        p.drawRect(QRectF(24, 9, 2, 3))
        p.drawRect(QRectF(24, 15, 2, 3))
        p.drawRect(QRectF(24, 21, 2, 3))
    elif kind == "trim":
        # Scissors icon for non-destructive timeline Cut / Trim
        p.drawEllipse(QRectF(5, 6, 7, 7))
        p.drawEllipse(QRectF(5, 19, 7, 7))
        p.drawLine(QPointF(11.5, 11), QPointF(26, 22))
        p.drawLine(QPointF(11.5, 21), QPointF(26, 10))
    elif kind == "sidebar_left":
        # Antigravity-style left sidebar toggle (filled panel when active)
        p.drawRoundedRect(QRectF(4, 6, 24, 20), 3.5, 3.5)
        p.drawLine(QPointF(12, 6), QPointF(12, 26))
        if on:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(col)
            p.drawRoundedRect(QRectF(6, 8, 4.5, 16), 1.5, 1.5)
    elif kind == "sidebar_right":
        # Antigravity-style right sidebar toggle (filled panel when active)
        p.drawRoundedRect(QRectF(4, 6, 24, 20), 3.5, 3.5)
        p.drawLine(QPointF(20, 6), QPointF(20, 26))
        if on:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(col)
            p.drawRoundedRect(QRectF(21.5, 8, 4.5, 16), 1.5, 1.5)
    elif kind == "flip_h":
        # Mirror left/right across a vertical center axis
        p.drawLine(QPointF(16, 5), QPointF(16, 27))
        p.setBrush(col)
        p.drawPolygon([QPointF(12, 9), QPointF(5, 16), QPointF(12, 23)])
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPolygon([QPointF(20, 9), QPointF(27, 16), QPointF(20, 23)])
    elif kind == "flip_v":
        # Mirror up/down across a horizontal center axis
        p.drawLine(QPointF(5, 16), QPointF(27, 16))
        p.setBrush(col)
        p.drawPolygon([QPointF(9, 12), QPointF(16, 5), QPointF(23, 12)])
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPolygon([QPointF(9, 20), QPointF(16, 27), QPointF(23, 20)])
    p.end()
    return QIcon(pm)


def make_vertical_text_icon(text: str, color: str = "#cccccc", font: QFont | None = None) -> QIcon:
    """Renders text rotated 90° (reads bottom-to-top) for vertical dock tabs."""
    pm = QPixmap(90, 20)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setPen(QColor(color))
    f = QFont(font) if font is not None else QFont()
    f.setBold(True)
    if font is None:
        f.setPointSize(10)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, text)
    p.end()
    return QIcon(pm.transformed(QTransform().rotate(-90)))


def make_circle_cursor_pixmap(diameter: float, color: QColor, thickness: int = 2, dot: bool = True) -> QPixmap:
    """Renders a brush-size circle cursor pixmap with a dark halo for visibility on any background."""
    d = max(3.0, float(diameter))
    pad = int(thickness) + 4
    size = int(round(d + pad * 2)) + 1
    pm = QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    c = QPointF(size / 2.0, size / 2.0)
    rad = d / 2.0
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(QPen(QColor(0, 0, 0, 170), thickness + 2))
    p.drawEllipse(c, rad + 0.5, rad + 0.5)
    p.setPen(QPen(color, max(1, int(thickness))))
    p.drawEllipse(c, rad + 0.5, rad + 0.5)
    if dot:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawEllipse(c, 1.4, 1.4)
    p.end()
    return pm


APP_DIR = Path(__file__).resolve().parent

# ===========================================================================
# ██ ICON FOLDER — replace PNGs here to reskin buttons ██
#
# ensure_icon_assets() exports every built-in icon to  APP_DIR/icons/<name>.png
# (once, only for missing files) and writes icons/names.txt describing each.
# make_tool_icon() / make_nav_icon() prefer a user-supplied PNG in that folder
# over the built-in vector art, so swapping a file instantly reskins the app.
# Widgets painted in code (no icon file): volume button, pen-size slider,
# onion-skin pill, tool size button — see PAINTED_WIDGETS note in names.txt.
# ===========================================================================
ICONS_DIR = APP_DIR / "icons"

# name -> human-readable description (also written to icons/names.txt)
ICON_NAMES: dict[str, str] = {
    "pen": "Pen / eraser tool",
    "eye": "Show / hide notes",
    "trash": "Clear drawings on this frame",
    "loop": "Loop playback",
    "audio": "Audio playback toggle",
    "play": "Play",
    "pause": "Pause",
    "plus": "Add files / frames",
    "open": "Open shot list folder",
    "save": "Save scene",
    "x": "Close / remove item",
    "view_nav": "Zoom / Pan / Reset view",
    "onion": "Onion skin toggle",
    "grid": "Thumbnails toggle",
    "picker": "Color picker (eyedropper)",
    "slider_hardness": "Brush hardness slider logo",
    "slider_opacity": "Pen opacity slider logo",
    "slider_clip": "Clip opacity slider logo",
    "slider_notes": "Notes opacity slider logo",
    "slider_lazy": "Lazy mouse smoothing slider logo",
    "nav_prev": "Previous frame (<)",
    "nav_next": "Next frame (>)",
    "nav_prev_dot": "Jump to previous drawing (|<)",
    "nav_next_dot": "Jump to next drawing (>||)",
    "shot_prev": "Previous shot in the shot list",
    "shot_next": "Next shot in the shot list",
    "overlay": "Overlay layer toggle (always-visible arcs / marks)",
    "trim": "Cut / Trim timeline (non-linear)",
}


def _render_icon_png(name: str) -> QPixmap:
    """Built-in vector art for one icon-folder entry."""
    if name.startswith("slider_"):
        kind = name[len("slider_"):]
        pm = QPixmap(128, 128)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.scale(4.0, 4.0)
        if kind == "hardness":
            _paint_hardness_glyph(p, 17.0, 16.0, 8.0)
        else:
            {"opacity": _paint_opacity_glyph,
             "clip": _paint_clip_glyph,
             "notes": _paint_notes_glyph,
             "lazy": _paint_lazy_glyph}[kind](p, 16.0, 16.0)
        p.end()
        return pm
    if name.startswith("nav_"):
        direction = "prev" if "prev" in name else "next"
        return make_nav_icon(direction, with_dot=name.endswith("_dot")).pixmap(64, 44)
    return make_tool_icon(name).pixmap(64, 64)


def ensure_icon_assets() -> None:
    """
    Exports every ICON_NAMES entry to ICONS_DIR as <name>.png (missing files
    only) and writes names.txt. Runs at startup; cheap after the first run.
    Delete a PNG to regenerate the default artwork for it.
    """
    try:
        ICONS_DIR.mkdir(exist_ok=True)
        for name, desc in ICON_NAMES.items():
            f = ICONS_DIR / f"{name}.png"
            if not f.is_file():
                _render_icon_png(name).save(str(f), "PNG")
        lines = ["InkIt icon folder — replace any .png to reskin that button.",
                 "Delete a png to restore the built-in vector art on next start.", ""]
        lines += [f"{n}.png  |  {d}" for n, d in ICON_NAMES.items()]
        lines += ["", "Painted in code (no icon file): audio volume button,",
                  "pen/eraser size button, onion spin pills, eyedropper pointer."]
        (ICONS_DIR / "names.txt").write_text("\n".join(lines), encoding="utf-8")
    except OSError:
        pass


def app_icon_path() -> Path:
    """Finds icon.ico / icon.png across development and frozen standalone modes."""
    if getattr(sys, "frozen", False):
        if hasattr(sys, "_MEIPASS"):
            meipass = Path(sys._MEIPASS)
            if (meipass / "icon.ico").is_file():
                return meipass / "icon.ico"
            if (meipass / "icon.png").is_file():
                return meipass / "icon.png"
        exe_dir = Path(sys.executable).parent
        if (exe_dir / "icon.ico").is_file():
            return exe_dir / "icon.ico"
        if (exe_dir / "icon.png").is_file():
            return exe_dir / "icon.png"
    png = APP_DIR / "icon.png"
    ico = APP_DIR / "icon.ico"
    if ico.is_file():
        return ico
    return png


def write_default_icon(path: Path) -> None:
    """Generates procedural default InkIt icon and saves to disk if missing."""
    img = QImage(256, 256, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setBrush(QColor("#1c1c22"))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(8, 8, 240, 240, 48, 48)
    p.setPen(QPen(QColor("#3d5afe"), 10))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(40, 56, 176, 144, 16, 16)
    p.setPen(QPen(QColor("#ffcc00"), 14, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    p.drawLine(QPointF(78, 168), QPointF(118, 108))
    p.drawLine(QPointF(118, 108), QPointF(148, 148))
    p.drawLine(QPointF(148, 148), QPointF(188, 88))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#ffcc00"))
    p.drawEllipse(QPointF(78, 168), 9, 9)
    p.drawEllipse(QPointF(188, 88), 9, 9)
    p.end()
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(path))


# ===========================================================================
# 6. TIME & AUTOSAVE UTILITIES
# ===========================================================================

SWATCH_COLORS_DEFAULT = ("#ff3b30", "#ffcc00", "#34c759", "#007aff")


def default_settings() -> dict:
    """Returns default settings dictionary."""
    return {
        "tool": "pen",
        "overlay_draw": False,
        "color": "#ff3b30",
        "swatch_colors": list(SWATCH_COLORS_DEFAULT),
        "brush": 6,
        "hardness": 100,
        "lazy_mouse": 0,
        "pen_antialias": True,
        "cursor_mode": "circle",
        "cursor_custom": "",
        "cursor_color": "#ffffff",
        "cursor_width": 2,
        "cursor_dot": True,
        "pen_opacity": 100,
        "clip_opacity": 100,
        "notes_opacity": 100,
        "fade_color": "#ffffff",
        "notes_visible": True,
        "time_mode": "frames",
        "loop": True,
        "audio": True,
        "volume": 100,
        "export_audio": True,
        "always_on_top": False,
        "last_open_dir": "",
        "last_save_dir": "",
        "last_export_dir": "",
        "queue_side": "left",
        "open_behavior": "replace",  # double-click while running: replace | queue | new_instance
        "autosave_dir": "",
        "autosave_autodelete": True,   # Settings ▸ Autosave: purge old autosave files
        "autosave_max_days": 90,       # age threshold in days (1..365), default 3 months
        "win_geometry": "",
        "recent_open": [],
        "recent_saved": [],
        "pen_recent": ["#ff3b30", "#ffcc00", "#34c759", "#007aff", "#ffffff", "#000000"],
        "fade_recent": ["#ffffff", "#000000", "#888888"],
        "maya_sync": False,
        "maya_offset": 0,  # Maya frame = InkIt frame number + offset (0: InkIt 1 = Maya 1)
        "maya_offsets": {},
        "maya_port": 6005,
        "maya_send_port": 6006,
    }


def default_autosave_dir() -> Path:
    """Returns default autosave path in user Documents folder."""
    p = Path.home() / "Documents" / "InkIt" / "Autosave"
    p.mkdir(parents=True, exist_ok=True)
    return p


def is_autosave_name(path: str | Path) -> bool:
    """Checks if a filepath belongs to an autosaved file."""
    n = Path(path).name.lower()
    return n.endswith("_autosave.inkit") or n.endswith("_autosave.framenotes.json") or n.endswith("_autosave.json")


def format_time(frame: int, fps: float) -> str:
    """Formats frame count into timecode string: HH:MM:SS:FF or MM:SS:FF."""
    fps = fps if fps > 1e-3 else 24.0
    total = frame / fps
    hours = int(total // 3600)
    minutes = int((total % 3600) // 60)
    seconds = int(total % 60)
    frac = total - int(total)
    ff = int(round(frac * fps))
    if ff >= int(round(fps)):
        ff = 0
        seconds += 1
        if seconds >= 60:
            seconds = 0
            minutes += 1
            if minutes >= 60:
                minutes = 0
                hours += 1
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}:{ff:02d}"
    return f"{minutes}:{seconds:02d}:{ff:02d}"


# ===========================================================================
# 7. DRAWING CANVAS (Canvas Widget)
# ===========================================================================

class Canvas(QWidget):
    """
    Central interactive viewport for video presentation and drawing.
    - Handles letterbox aspect-ratio scaling
    - Renders pressure-sensitive geometric strokes with sub-pixel interpolation
    - Handles mouse, stylus tablet, and mouse wheel input events
    """
    strokeFinished = Signal()
    toolFromTablet = Signal(str)
    frameDelta = Signal(int)
    scrubToRatio = Signal(float)

    antialias = True
    hardness = 1.0

    def __init__(self, project: Project) -> None:
        super().__init__()
        self.project = project
        self.setMouseTracking(True)
        self.setTabletTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents, True)

        # Drawing state & visual settings
        self.image: QImage | None = None
        self.tool = "pen"                   # 'pen' or 'eraser'
        self.color = QColor("#ff3b30")      # Current stroke color
        self.brush = 6.0                    # Base stroke width in pixels
        self.pen_opacity = 1.0              # Stroke opacity (0.0 to 1.0)
        self.lazy_strength = 0.0            # Lazy mouse / stroke stabilization (0..1)
        self._smooth_pos: QPointF | None = None
        self.clip_opacity = 1.0             # Video clip background opacity (0.0 to 1.0)
        self.notes_opacity = 1.0            # Annotations layer opacity (0.0 to 1.0)
        self.notes_visible = True           # Master visibility toggle for annotations
        self.frame_overlay = False          # HUD frame counter (never exported)
        self.frame_overlay_text = ""
        # A/B compare: B frame shown via wipe or side-by-side; drawings stay on A
        self.compare_image: QImage | None = None
        self.compare_mode = "off"      # 'off' (A only) | 'bonly' | 'wipe' | 'side' | 'overlay'
        self.compare_wipe = 0.5        # wipe split position across A (0..1)
        self.compare_opacity = 0.5     # B opacity in overlay mode (0..1)
        self.compare_labels = ("A", "B")
        self.theme = dict(THEMES["dark"])   # Active palette for painted chrome
        self.current_frame = 0              # Currently displayed frame index
        self._dst = QRectF()                # Video drawing rect inside canvas viewport
        self._drawing = False
        self._stroke: Stroke | None = None
        self._using_tablet = False
        self._tablet_eraser = False
        self._pre_erase_tool: str | None = None
        # Viewport zoom / pan (Alt+Right-drag zoom, Alt+Middle-drag pan, Alt+DblClick reset)
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self.flip_h: bool = False
        self.flip_v: bool = False
        self._zooming = False
        self._panning = False
        self._zoom_y0 = 0.0
        self._zoom_start = 1.0
        self._pan_pos = QPointF(0.0, 0.0)
        self._pan_start = QPointF(0.0, 0.0)
        # Manual double-click tracking (tablet events carry no DblClick type)
        self._alt_tap_last_t = 0.0
        self._alt_tap_last_pos = QPointF(0.0, 0.0)
        self._alt_tap_last_btn: Qt.MouseButton | None = None
        # Toolbar View nav mode: middle-drag pans, right-drag zooms, and
        # double-clicks reset (right=zoom, middle=pan, left=both).
        self._nav_mode = False
        self._gesture_btn: Qt.MouseButton | None = None
        self._gesture_moved = False  # true once an active drag exceeds tap tolerance
        self._middle_scrub = False
        self._middle_last_x = 0.0
        self._scrub_acc = 0.0
        self._scrub_timer = QTimer(self)
        self._scrub_timer.setInterval(15)
        self._scrub_timer.timeout.connect(self._scrub_poll)
        self.fade_color = QColor("#ffffff") # Background fade color behind transparent clip
        self.hardness = 1.0                 # Brush hardness (0.0 soft .. 1.0 hard)
        self.pressure_curve = [list(p) for p in DEFAULT_PRESSURE_CURVE]  # stylus pressure -> width fraction of pen size
        self.is_board = False              # Blank drawing-board mode (no media loaded)
        self.board_bg = QColor("#ffffff")  # Board page background color
        self.onion_enabled = False         # Onion skin ghosting toggle
        self.onion_prev = QColor("#c248ff")
        self.onion_next = QColor("#33ccff")
        self.onion_opacity = 0.35
        self.onion_depth_prev = 1   # how many drawings back to ghost
        self.onion_depth_next = 1   # how many drawings ahead to ghost
        self.antialias = True               # Pen antialiasing toggle
        self.cursor_mode = "circle"         # 'circle' | 'crosshair' | 'default' | 'custom'
        self.cursor_custom = ""             # Path to custom cursor image
        self.cursor_color = QColor("#ffffff")
        self.cursor_width = 2
        self.cursor_dot = True
        self._cursor_cache: dict[tuple, QPixmap] = {}
        self._cursor_override = False
        self._apply_brush_cursor()
        self._committed: QImage | None = None   # Cached render of finished strokes on this frame
        self._active: QImage | None = None      # Incremental layer for the in-progress stroke
        self._cache_key = None
        self._n_committed = 0                   # Strokes baked into _committed
        self._rendered = 0                      # Points of active stroke already painted
        self.overlay_draw = False               # When True, new strokes go to the overlay layer
        self._overlay_img: QImage | None = None  # Cached render of all committed overlay strokes
        self._overlay_active: QImage | None = None  # Incremental layer for in-progress overlay stroke
        self._overlay_n = 0                     # Overlay strokes baked into _overlay_img
        self._overlay_rendered = 0              # Points of active overlay stroke already painted
        self._ghost_cache: dict = {}            # LRU {frame: (QImage, sig)} for onion ghosts
        self._ghost_gkey = None                 # invalidation key for _ghost_cache
        self._resize_suppress = False           # live-resize: reuse last stroke cache

    def set_nav_mode(self, on: bool) -> None:
        """Activates the toolbar View nav gestures (False disables)."""
        self._nav_mode = bool(on)
        if not self._nav_mode and not self._zooming and not self._panning:
            self._apply_brush_cursor()

    def set_cursor_config(self, mode: str, custom: str, color: QColor, width: int, dot: bool) -> None:
        """Applies cursor preferences from Settings and refreshes the active cursor."""
        self.cursor_mode = mode if mode in ("circle", "crosshair", "default", "custom") else "circle"
        self.cursor_custom = custom
        self.cursor_color = QColor(color)
        self.cursor_width = max(1, min(6, int(width)))
        self.cursor_dot = bool(dot)
        self._cursor_cache.clear()
        self._apply_brush_cursor()

    def _draw_width(self) -> float:
        """Effective stroke width for the current brush — size 1 renders as an ultra-fine 0.1px hairline."""
        return 0.1 if self.brush <= 1.5 else float(self.brush)

    def _brush_cursor_pixmap(self) -> QPixmap:
        w = self._draw_width()
        key = (round(float(w), 2), self.cursor_color.name(), self.cursor_width, self.cursor_dot)
        pm = self._cursor_cache.get(key)
        if pm is None:
            pm = make_circle_cursor_pixmap(w, self.cursor_color, self.cursor_width, self.cursor_dot)
            self._cursor_cache[key] = pm
        return pm

    def _configured_cursor(self) -> QCursor:
        """Builds the QCursor matching current preferences (circle sized to brush by default)."""
        mode = self.cursor_mode
        if mode == "crosshair":
            return QCursor(Qt.CursorShape.CrossCursor)
        if mode == "default":
            return QCursor(Qt.CursorShape.ArrowCursor)
        if mode == "custom" and self.cursor_custom:
            pm = QPixmap(self.cursor_custom)
            if not pm.isNull():
                if pm.width() > 48 or pm.height() > 48:
                    pm = pm.scaled(
                        48, 48, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
                    )
                return QCursor(pm, 0, 0)
        pm = self._brush_cursor_pixmap()
        return QCursor(pm, pm.width() // 2, pm.height() // 2)

    def _apply_brush_cursor(self) -> None:
        """Installs the configured mouse cursor for hovering the canvas."""
        self.setCursor(self._configured_cursor())

    def _push_draw_cursor(self) -> None:
        """Locks the configured cursor for the whole stroke via an application
        override, so spurious enter/leave events or tablet grabs can't flip it
        back to the system arrow mid-draw."""
        if not self._cursor_override:
            QApplication.setOverrideCursor(self._configured_cursor())
            self._cursor_override = True

    def _pop_draw_cursor(self) -> None:
        if self._cursor_override:
            QApplication.restoreOverrideCursor()
            self._cursor_override = False

    def enterEvent(self, ev) -> None:
        self._apply_brush_cursor()
        super().enterEvent(ev)

    def leaveEvent(self, ev) -> None:
        self.unsetCursor()
        super().leaveEvent(ev)

    def set_frame_image(self, img: QImage | None) -> None:
        """Updates currently displayed video frame image and repaints."""
        self.image = img
        self.update()

    def _ensure_cache(self) -> None:
        """Rebuilds the committed-stroke cache only when frame/size/project/undo state changes.

        While drawing, the in-progress stroke lives only in _active, so starting or
        finishing a stroke never triggers a full-frame rebuild.
        """
        sz = self.size()
        if sz.width() <= 0 or sz.height() <= 0:
            self._committed = None
            self._cache_key = None
            return
        strokes = self.project.strokes_at(self.current_frame)
        total = len(strokes)
        key = (
            id(self.project), self.current_frame, sz.width(), sz.height(),
            bool(getattr(self, "antialias", True)),
            round(self._zoom, 3), round(self._pan.x()), round(self._pan.y()),
        )
        expected = self._n_committed + (1 if self._drawing else 0)
        if key == self._cache_key and self._committed is not None and total == expected:
            return
        n = total
        if self._drawing and n and strokes[-1] is self._stroke:
            n -= 1
        img = QImage(sz, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        ip = QPainter(img)
        ip.setRenderHint(QPainter.RenderHint.Antialiasing, bool(getattr(self, "antialias", True)))
        for s in strokes[:n]:
            self._paint_stroke(ip, s, self._dst)
        ip.end()
        self._committed = img
        self._active = None
        self._rendered = 0
        self._n_committed = n
        self._cache_key = key

    def _ensure_active(self) -> None:
        """Paints only the newly added points of the in-progress stroke (incremental)."""
        if not self._drawing or self._stroke is None:
            return
        if self.overlay_draw:
            if self._overlay_active is None or self._overlay_active.size() != self.size():
                img = QImage(self.size(), QImage.Format.Format_ARGB32_Premultiplied)
                img.fill(Qt.GlobalColor.transparent)
                self._overlay_active = img
                self._overlay_rendered = 0
            rendered = self._overlay_rendered
            target = self._overlay_active
        else:
            if self._active is None or self._active.size() != self.size():
                img = QImage(self.size(), QImage.Format.Format_ARGB32_Premultiplied)
                img.fill(Qt.GlobalColor.transparent)
                self._active = img
                self._rendered = 0
            rendered = self._rendered
            target = self._active
        pts = self._stroke.points
        if rendered >= len(pts):
            return
        p = QPainter(target)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, bool(getattr(self, "antialias", True)))
        if self._stroke.eraser:
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
            self._stroke_geometry(p, self._stroke, self._dst, QColor(0, 0, 0, 255), seg_from=rendered)
        elif float(getattr(self._stroke, "hardness", 1.0)) < 0.995:
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Lighten)
            self._soft_stroke(p, self._stroke, self._dst, QColor(self._stroke.color), seg_from=rendered)
        else:
            col = QColor(self._stroke.color)
            col.setAlpha(255)
            self._stroke_geometry(p, self._stroke, self._dst, col, seg_from=rendered)
        p.end()
        if self.overlay_draw:
            self._overlay_rendered = len(pts)
        else:
            self._rendered = len(pts)

    def _ensure_overlay_cache(self) -> None:
        """Renders all committed overlay strokes into _overlay_img (always-visible layer)."""
        sz = self.size()
        if sz.width() <= 0 or sz.height() <= 0:
            self._overlay_img = None
            return
        strokes = self.project.overlay_strokes
        total = len(strokes)
        if self._overlay_img is None or self._overlay_img.size() != sz or self._overlay_n != total:
            img = QImage(sz, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(Qt.GlobalColor.transparent)
            ip = QPainter(img)
            ip.setRenderHint(QPainter.RenderHint.Antialiasing, bool(getattr(self, "antialias", True)))
            for s in strokes:
                if s is self._stroke and self._drawing:
                    continue  # in-progress overlay stroke lives in _overlay_active
                self._paint_stroke(ip, s, self._dst)
            ip.end()
            self._overlay_img = img
            self._overlay_n = total


    def _compare_active(self) -> bool:
        return self.compare_mode in ("wipe", "side", "bonly", "overlay") and self.compare_image is not None and not self.compare_image.isNull()

    def _layout_rect(self) -> QRect:
        """Viewport area for clip A: the left half in side-by-side compare."""
        r = self.rect()
        if self.compare_mode == "side" and self._compare_active():
            return QRect(r.x(), r.y(), r.width() // 2 - 2, r.height())
        return r

    def _compare_side_rect(self) -> QRectF:
        """Letterboxed rect for clip B in the right half (side-by-side)."""
        r = self.rect()
        half = QRectF(r.x() + r.width() // 2 + 2, r.y(), r.width() - r.width() // 2 - 2, r.height())
        img = self.compare_image
        sc = min(half.width() / max(img.width(), 1), half.height() / max(img.height(), 1))
        w, h = img.width() * sc, img.height() * sc
        return QRectF(half.x() + (half.width() - w) / 2, half.y() + (half.height() - h) / 2, w, h)

    def _draw_compare(self, p: QPainter) -> None:
        """Paints clip B (wipe over A's rect, or in the right half) plus A/B badges."""
        if not self._compare_active() or self._dst.isEmpty():
            return
        cmp_img = self.compare_image.mirrored(self.flip_h, self.flip_v) if (self.flip_h or self.flip_v) else self.compare_image
        if self.compare_mode in ("bonly", "overlay"):
            p.save()
            p.setOpacity(1.0 if self.compare_mode == "bonly" else min(max(self.compare_opacity, 0.0), 1.0))
            p.drawImage(self._dst, cmp_img)
            p.restore()
            a_box = QPointF(self._dst.x() + 10, self._dst.bottom() - 34)
            b_box = QPointF(self._dst.right() - 10, self._dst.bottom() - 34)
        elif self.compare_mode == "wipe":
            x = self._dst.x() + self._dst.width() * min(max(self.compare_wipe, 0.0), 1.0)
            clip = QRectF(x, self._dst.y(), self._dst.right() - x, self._dst.height())
            p.save()
            p.setClipRect(clip)
            p.drawImage(self._dst, cmp_img)
            p.restore()
            p.setPen(QPen(QColor("#ffffff"), 2))
            p.drawLine(QPointF(x, self._dst.top()), QPointF(x, self._dst.bottom()))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#ffffff"))
            p.drawEllipse(QPointF(x, self._dst.center().y()), 6, 6)
            a_box = QPointF(self._dst.x() + 10, self._dst.bottom() - 34)
            b_box = QPointF(self._dst.right() - 10, self._dst.bottom() - 34)
        else:
            br = self._compare_side_rect()
            p.drawImage(br, cmp_img)
            a_box = QPointF(self._dst.x() + 10, self._dst.bottom() - 34)
            b_box = QPointF(br.right() - 10, br.bottom() - 34)
        f = self.font()
        f.setBold(True)
        f.setPointSize(10)
        p.setFont(f)
        fm = p.fontMetrics()
        badges = [(a_box, self.compare_labels[0], False), (b_box, self.compare_labels[1], True)]
        if self.compare_mode == "bonly":
            badges = badges[1:]
        elif self.compare_mode == "overlay":
            badges[1] = (b_box, f"{self.compare_labels[1]}  {int(round(self.compare_opacity * 100))}%", True)
        for (pt, text, right) in badges:
            tw = fm.horizontalAdvance(text) + 14
            rect = QRectF(pt.x() - tw if right else pt.x(), pt.y(), tw, 24)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 160))
            p.drawRoundedRect(rect, 4, 4)
            p.setPen(QColor("#ffcc00") if not right else QColor("#33d6ff"))
            p.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), text)

    def _fit(self) -> QRectF:
        """Calculates letterboxed rectangle preserving media aspect ratio, with zoom/pan applied."""
        if self.is_board:
            # Boards have no decoded frame — size the page from project dimensions
            iw, ih = int(self.project.width or 1920), int(self.project.height or 1080)
        elif self.image is None or self.image.isNull():
            return QRectF()
        else:
            iw, ih = self.image.width(), self.image.height()
        wr = self._layout_rect()
        scale = min(wr.width() / max(iw, 1), wr.height() / max(ih, 1))
        w, h = iw * scale, ih * scale
        x = wr.x() + (wr.width() - w) / 2
        y = wr.y() + (wr.height() - h) / 2
        z, pan = self._zoom, self._pan
        if z != 1.0 or not pan.isNull():
            c = QPointF(wr.center().x() + pan.x(), wr.center().y() + pan.y())
            w *= z
            h *= z
            x = c.x() - w / 2.0
            y = c.y() - h / 2.0
        return QRectF(x, y, w, h)

    def set_flip(self, flip_h: bool | None = None, flip_v: bool | None = None) -> None:
        """Sets horizontal (left/right) and/or vertical (up/down) canvas flip."""
        changed = False
        if flip_h is not None and bool(flip_h) != self.flip_h:
            self.flip_h = bool(flip_h)
            changed = True
        if flip_v is not None and bool(flip_v) != self.flip_v:
            self.flip_v = bool(flip_v)
            changed = True
        if changed:
            self._committed = None
            self._overlay_img = None
            self.update()

    def _norm_to_screen(self, pt: Point, r: QRectF) -> QPointF:
        """Maps normalized 0..1 video-space point to screen coordinates (respecting flip)."""
        nx = (1.0 - pt.x) if self.flip_h else pt.x
        ny = (1.0 - pt.y) if self.flip_v else pt.y
        return QPointF(r.x() + nx * r.width(), r.y() + ny * r.height())

    def _to_norm(self, pos: QPointF) -> QPointF | None:
        """Converts screen pixel coordinates into normalized 0.0-1.0 video space."""
        r = self._dst
        if r.isEmpty() or r.width() <= 0 or r.height() <= 0:
            return None
        nx = min(max((pos.x() - r.x()) / r.width(), 0.0), 1.0)
        ny = min(max((pos.y() - r.y()) / r.height(), 0.0), 1.0)
        if self.flip_h:
            nx = 1.0 - nx
        if self.flip_v:
            ny = 1.0 - ny
        return QPointF(nx, ny)

    def _fit_base_width(self) -> float:
        """Fit-to-window page width (zoom=1, pan=0) for the current viewport."""
        z = getattr(self, "_zoom", 1.0)
        pan = getattr(self, "_pan", QPointF(0.0, 0.0))
        self._zoom, self._pan = 1.0, QPointF(0.0, 0.0)
        try:
            return self._fit().width()
        finally:
            self._zoom, self._pan = z, pan

    def _page_scale(self, r: QRectF) -> float:
        """Page-space scale of rect r: 1.0 == fit-to-window; == current zoom on canvas."""
        try:
            base = self._fit_base_width()
        except Exception:
            # Off-canvas renderers (video export) paint at native page size.
            return 1.0
        return r.width() / base if base > 1e-6 else 1.0

    def paintEvent(self, _ev) -> None:
        """Paints the background canvas, video frame, and frame annotations."""
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(self.theme.get("bg", "#1a1a1c")))  # Viewport background
        self._dst = self._fit()
        if self.image and not self.image.isNull() and not self._dst.isEmpty() and not self.is_board:
            p.fillRect(self._dst, self.fade_color)
            p.setOpacity(self.clip_opacity)
            img = self.image.mirrored(self.flip_h, self.flip_v) if (self.flip_h or self.flip_v) else self.image
            p.drawImage(self._dst, img)
            p.setOpacity(1.0)
            self._draw_compare(p)
        elif self.is_board:
            # Blank drawing board: solid page in the board background color
            if not self._dst.isEmpty():
                p.fillRect(self._dst, self.board_bg)
        else:
            # Startup placeholder — invite drag & drop
            p.setPen(QColor(self.theme.get("muted", "#888888")))
            f = self.font()
            f.setPointSize(max(14, int(self.height() / 26)))
            f.setBold(True)
            p.setFont(f)
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Drag your videos/images here")
            p.end()
            return

        if not self.notes_visible or self.notes_opacity <= 0:
            # Notes hidden — the frame counter HUD stays visible
            self._draw_frame_hud(p)
            p.end()
            return

        # Onion skin: ghosted previous/next drawings (boards & clips); always visible,
        # even mid-stroke, so you draw over the ghosts.
        if (
            getattr(self, "onion_enabled", False)
            and self.project is not None
            and self.project.frame_count > 1
            and not self._dst.isEmpty()
        ):
            self._draw_onion(p)

        # Composite cached layers: finished strokes + in-progress stroke (incremental)
        if not (self._resize_suppress and self._committed is not None and not self._drawing):
            self._ensure_cache()
            self._ensure_active()
            p.setOpacity(self.notes_opacity)
            if (
                self._drawing and self._stroke is not None and self._stroke.eraser
                and self._committed is not None
            ):
                combined = QImage(self._committed)
                cp = QPainter(combined)
                cp.setRenderHint(QPainter.RenderHint.Antialiasing, bool(getattr(self, "antialias", True)))
                cp.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
                self._stroke_geometry(cp, self._stroke, self._dst, QColor(0, 0, 0, 255))
                cp.end()
                p.drawImage(0, 0, combined)
            else:
                if self._committed is not None:
                    p.drawImage(0, 0, self._committed)
                if self._active is not None and self._drawing and self._stroke is not None:
                    p.setOpacity(self.notes_opacity * min(max(self._stroke.opacity, 0.0), 1.0))
                    p.drawImage(0, 0, self._active)
        else:
            # Live resizing: reuse the last stroke render (scaled) for snappy
            # feedback; the accurate cache rebuild runs once the resize settles.
            p.setOpacity(self.notes_opacity)
            p.drawImage(self.rect(), self._committed)

        # Always-visible overlay layer (arcs / tracking marks): drawn on top of
        # the current frame's notes, independent of which frame is shown.
        if self.project is not None and (self.project.overlay_strokes or self.overlay_draw):
            self._ensure_overlay_cache()
            self._ensure_active()
            p.setOpacity(self.notes_opacity)
            if self._overlay_img is not None:
                p.drawImage(0, 0, self._overlay_img)
            if self._overlay_active is not None and self._drawing and self._stroke is not None and self.overlay_draw:
                p.setOpacity(self.notes_opacity * min(max(self._stroke.opacity, 0.0), 1.0))
                p.drawImage(0, 0, self._overlay_active)
            p.setOpacity(1.0)

        # Frame counter HUD (screen-only; never part of exports)
        self._draw_frame_hud(p)
        self._draw_text_notes(p)
        p.end()

    def _draw_text_notes(self, p: QPainter) -> None:
        """Typed review notes covering this frame, as a caption at the bottom-left."""
        if not getattr(self, "show_text_notes", True) or self.project is None:
            return
        notes = self.project.notes_at(self.current_frame) if hasattr(self.project, "notes_at") else []
        if not notes:
            return
        text = "\n".join(n.get("text", "").strip() for n in notes if n.get("text", "").strip())
        if not text:
            return
        f = self.font()
        f.setPointSize(max(10, int(self.height() / 52)))
        p.setFont(f)
        pad = 10
        maxw = max(160.0, min(self.width() * 0.6, 720.0))
        br = p.fontMetrics().boundingRect(QRect(0, 0, int(maxw), 4000), int(Qt.TextFlag.TextWordWrap), text)
        box = QRectF(pad, self.height() - br.height() - pad * 3, br.width() + pad * 2, br.height() + pad)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 170))
        p.drawRoundedRect(box, 5, 5)
        p.setBrush(QColor("#33d6ff"))
        p.drawRoundedRect(QRectF(box.x(), box.y(), 3.0, box.height()), 1.5, 1.5)
        p.setPen(QColor("#f2f3f7"))
        p.drawText(box.adjusted(pad, pad / 2, -pad / 2, -pad / 2), int(Qt.TextFlag.TextWordWrap), text)

    def _draw_frame_hud(self, p: QPainter) -> None:
        """Draws the frame counter badge (top-left). Skipped when disabled/empty."""
        if not getattr(self, "frame_overlay", False) or not self.frame_overlay_text:
            return
        f = self.font()
        f.setBold(True)
        f.setPointSize(max(11, int(self.height() / 40)))
        p.setFont(f)
        text = self.frame_overlay_text
        metrics = p.fontMetrics()
        pad = 10
        tw = metrics.horizontalAdvance(text) + pad * 2
        th = metrics.height() + pad
        box = QRectF(pad, pad, tw, th)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 140))
        p.drawRoundedRect(box, 4, 4)
        p.setPen(QColor("#eeeeee"))
        p.drawText(box, int(Qt.AlignmentFlag.AlignCenter), text)

    def _onion_picks(self) -> list[tuple[int, QColor, int]]:
        """Nearest annotated drawings before/after the current frame (per drawing, not per frame).

        Returns [(frame, color, rank)] where rank 1 is closest and opacity fades with rank.
        """
        proj = self.project
        f0 = int(self.current_frame)
        dp = min(max(int(getattr(self, "onion_depth_prev", 1)), 0), 5)
        dn = min(max(int(getattr(self, "onion_depth_next", 1)), 0), 5)
        picks: list[tuple[int, QColor, int]] = []
        if dp > 0:
            before = [f for f in proj.annotated_frames() if f < f0][-dp:]
            for i, f in enumerate(reversed(before)):
                # rank 1 = the ghost NEAREST the current drawing (brightest)
                picks.append((f, self.onion_prev, i + 1))
        if dn > 0:
            after = [f for f in proj.annotated_frames() if f > f0][:dn]
            for i, f in enumerate(after):
                picks.append((f, self.onion_next, i + 1))
        return picks

    def _draw_onion(self, p: QPainter) -> None:
        """Renders previous/next *drawings* as tinted ghosts, cached per frame.

        Every ghosted drawing is pre-rendered once in DOCUMENT pixels into an
        LRU cache keyed by its frame. During playback only frames whose
        neighbours actually changed cost a rebuild — the rest are reused — so
        onion skinning no longer drags the frame rate down.
        """
        picks = self._onion_picks()
        if not picks:
            return
        pw = max(2, int(self.project.width or 1920))
        ph = max(2, int(self.project.height or 1080))
        wr = self._layout_rect()
        scale0 = min(wr.width() / max(pw, 1), wr.height() / max(ph, 1))
        base_w = max(1.0, float(pw) * scale0)
        wscale = float(pw) / base_w  # doc px per screen px at unzoomed fit
        gkey = (
            id(self.project), pw, ph,
            round(wscale, 4),
            int(getattr(self, "onion_depth_prev", 1)), int(getattr(self, "onion_depth_next", 1)),
            self.onion_prev.name(QColor.NameFormat.HexRgb), self.onion_next.name(QColor.NameFormat.HexRgb),
            bool(getattr(self, "antialias", True)),
        )
        cache = getattr(self, "_ghost_cache", None)
        if cache is None or getattr(self, "_ghost_gkey", None) != gkey:
            cache = {}
            self._ghost_cache = cache
            self._ghost_gkey = gkey
        out = []
        for f, col, rank in picks:
            strokes = self.project.strokes.get(f, [])
            sig = (
                col.name(QColor.NameFormat.HexRgb),
                len([s for s in strokes if s.points and not s.eraser]),
                sum(len(s.points) for s in strokes),
            )
            ent = cache.pop(f, None)
            if ent is not None and ent[1] == sig:
                cache[f] = ent  # LRU touch
                out.append((ent[0], rank))
                continue
            built = self._build_onion_ghosts([(f, col, rank)], pw, ph, wscale)
            if not built:
                continue
            cache[f] = (built[0][0], sig)
            if len(cache) > 16:
                cache.pop(next(iter(cache)))
            out.append((built[0][0], rank))
        base_op = min(max(getattr(self, "onion_opacity", 0.35), 0.05), 1.0)
        for (ghost, rank) in out:
            p.setOpacity(base_op * (0.65 ** (rank - 1)))
            p.drawImage(self._dst, ghost)
        p.setOpacity(1.0)

    def _build_onion_ghosts(self, picks, pw: int, ph: int, wscale: float):
        """Pre-renders each ghosted drawing into its own document-space image."""
        out = []
        dst = QRectF(0.0, 0.0, float(pw), float(ph))
        for f, col, rank in picks:
            strokes = [s for s in self.project.strokes.get(f, []) if s.points and not s.eraser]
            if not strokes:
                continue
            ghost = QImage(pw, ph, QImage.Format.Format_ARGB32_Premultiplied)
            ghost.fill(Qt.GlobalColor.transparent)
            gp = QPainter(ghost)
            gp.setRenderHint(QPainter.RenderHint.Antialiasing, bool(getattr(self, "antialias", True)))
            for s in strokes:
                tinted = Stroke(
                    color=col.name(QColor.NameFormat.HexRgb),
                    base_width=max(0.1, s.base_width * wscale),
                    eraser=False,
                    opacity=s.opacity,
                    hardness=float(getattr(s, "hardness", 1.0)),
                    points=list(s.points),
                )
                self._paint_stroke(gp, tinted, dst)
            gp.end()
            out.append((ghost, rank))
        return out

    def _paint_stroke(self, p: QPainter, s: Stroke, r: QRectF) -> None:
        """Paints a single Stroke onto target painter."""
        if len(s.points) < 1:
            return
        if s.eraser:
            # Eraser clears pixels directly
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
            col = QColor(0, 0, 0, 255)
            self._stroke_geometry(p, s, r, col)
            return

        # Draw stroke fully opaque on an isolated layer, then composite once at stroke opacity.
        # This prevents overlapping stamp points from accumulating dark dots.
        op = min(max(s.opacity, 0.0), 1.0)
        col = QColor(s.color)
        col.setAlpha(255)
        soft = float(getattr(s, "hardness", 1.0)) < 0.995
        if op >= 0.999 and not soft:
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            self._stroke_geometry(p, s, r, col)
            return

        dev = p.device()
        layer = QImage(dev.width(), dev.height(), QImage.Format.Format_ARGB32_Premultiplied)
        layer.fill(Qt.GlobalColor.transparent)
        lp = QPainter(layer)
        lp.setRenderHint(QPainter.RenderHint.Antialiasing, bool(getattr(self, "antialias", True)))
        if soft:
            lp.setCompositionMode(QPainter.CompositionMode.CompositionMode_Lighten)
            self._soft_stroke(lp, s, r, col)
        else:
            self._stroke_geometry(lp, s, r, col)
        lp.end()
        p.save()
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        p.setOpacity(op)
        p.drawImage(0, 0, layer)
        p.restore()

    def _stroke_geometry(self, p: QPainter, s: Stroke, r: QRectF, col: QColor, seg_from: int = 1) -> None:
        """Geometric antialiased rendering engine with dynamic pressure response."""
        # Stroke widths live in PAGE space: they scale with zoom so ink looks
        # like real ink on paper (zoom in -> thicker lines, out -> thinner).
        k = self._page_scale(r)

        def to_screen(pt: Point) -> QPointF:
            return self._norm_to_screen(pt, r)

        def width_for(pr: float) -> float:
            return k * max(min(0.8, s.base_width), s.base_width * pr)

        pts = s.points
        p.setRenderHint(QPainter.RenderHint.Antialiasing, bool(getattr(self, "antialias", True)))
        if not pts:
            return

        # Leading round cap (also covers single-dot taps; keeps incremental == full render)
        if int(seg_from) <= 1:
            a0 = pts[0]
            p.setPen(QPen(col, width_for(a0.p), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.drawPoint(to_screen(a0))

        # Continuous smooth line interpolation
        for i in range(max(1, int(seg_from)), len(pts)):
            a, b = pts[i - 1], pts[i]
            pa, pb = to_screen(a), to_screen(b)
            wa, wb = width_for(a.p), width_for(b.p)
            dist = ((pb.x() - pa.x()) ** 2 + (pb.y() - pa.y()) ** 2) ** 0.5
            steps = max(1, int(dist / max(1.0, min(wa, wb) * 0.35)))
            for t in range(steps + 1):
                u = t / steps
                x = pa.x() + (pb.x() - pa.x()) * u
                y = pa.y() + (pb.y() - pa.y()) * u
                w = wa + (wb - wa) * u
                pen = QPen(col, w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
                p.setPen(pen)
                if t == 0:
                    p.drawPoint(QPointF(x, y))
                else:
                    prev_u = (t - 1) / steps
                    x0 = pa.x() + (pb.x() - pa.x()) * prev_u
                    y0 = pa.y() + (pb.y() - pa.y()) * prev_u
                    p.drawLine(QPointF(x0, y0), QPointF(x, y))

    def _soft_stroke(self, p: QPainter, s: Stroke, r: QRectF, col: QColor, seg_from: int = 1) -> None:
        """Soft brush engine: feathered radial-gradient stamps with max-alpha compositing."""
        h = min(max(float(getattr(s, "hardness", 1.0)), 0.0), 1.0)
        inner = 0.08 + 0.82 * h
        # Ease the feather falloff so low hardness feels airier: gamma > 1
        # thins the mid-feather ink at hardness 0 while hardness 100% keeps
        # its crisp near-linear edge.
        gamma = 1.0 + 0.70 * (1.0 - h)
        # Overlapping stamps accumulate alpha (Qt blends Lighten like
        # source-over), which re-saturates the feather and makes soft brushes
        # read hard. Keep the core opaque but scale the feather stops down at
        # low hardness so the outer envelope stays translucent.
        peak = 1.0 - 0.60 * (1.0 - h)
        edge = QColor(col.red(), col.green(), col.blue(), 0)

        def stamp(x: float, y: float, w: float) -> None:
            ri = w / 2.0
            # Qt rasterizes sub-pixel gradient ellipses as empty (worst on
            # exact pixel-corner centers), so keep a viable drawn radius AND
            # a viable visible core (~1.1px) for hairline brushes.
            rad = max(2.0 * k, ri)
            sc = min(1.0, max(0.55, ri / rad))
            g = QRadialGradient(x, y, rad)
            g.setColorAt(0.0, col)
            g.setColorAt(min(inner * sc, 0.995), col)
            span = max(1e-3, 1.0 - inner)
            base_a = col.alpha() * peak
            for tt in (0.25, 0.5, 0.75):
                a = int(round(base_a * ((1.0 - tt) ** gamma)))
                pos = min((inner + span * tt) * sc, 0.999)
                g.setColorAt(pos, QColor(col.red(), col.green(), col.blue(), a))
            g.setColorAt(min(sc, 1.0), edge)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QBrush(g))
            p.drawEllipse(QPointF(x, y), rad, rad)

        def to_screen(pt: Point) -> QPointF:
            return self._norm_to_screen(pt, r)

        k = self._page_scale(r)  # widths live in page space, like _stroke_geometry

        def width_for(pr: float) -> float:
            return k * max(min(0.8, s.base_width), s.base_width * pr)

        def step_for(w: float) -> float:
            # Space stamps as a fraction of the feather width so consecutive
            # outlines overlap smoothly at every hardness (no visible circles,
            # even on fast strokes with long segments).
            rad = w / 2.0
            feather = max(0.0, rad * (1.0 - inner))
            return max(0.6, rad * 0.12, min(feather * 0.18, rad * 0.45))

        pts = s.points
        if not pts:
            return
        if int(seg_from) <= 1:
            q0 = to_screen(pts[0])
            stamp(q0.x(), q0.y(), width_for(pts[0].p))
        for i in range(max(1, int(seg_from)), len(pts)):
            a, b = pts[i - 1], pts[i]
            pa, pb = to_screen(a), to_screen(b)
            wa, wb = width_for(a.p), width_for(b.p)
            dist = ((pb.x() - pa.x()) ** 2 + (pb.y() - pa.y()) ** 2) ** 0.5
            step = step_for(min(wa, wb))
            n = max(1, int(dist / step))
            for t in range(n + 1):
                u = t / n
                stamp(
                    pa.x() + (pb.x() - pa.x()) * u,
                    pa.y() + (pb.y() - pa.y()) * u,
                    wa + (wb - wa) * u,
                )

    def _begin(self, pos: QPointF, pressure: float, eraser: bool | None = None) -> None:
        """Starts a new stroke at position with given pressure."""
        n = self._to_norm(pos)
        if n is None:
            return
        use_eraser = self.tool == "eraser" if eraser is None else eraser
        self._drawing = True
        self._stroke = Stroke(
            color=self.color.name(QColor.NameFormat.HexRgb),
            base_width=self._draw_width(),
            eraser=use_eraser,
            opacity=self.pen_opacity,
            hardness=self.hardness,
            points=[Point(n.x(), n.y(), pressure)],
        )
        self.project.strokes_at(self.current_frame).append(self._stroke)
        if self.overlay_draw:
            # Overlay strokes live in a frame-independent layer
            self.project.strokes_at(self.current_frame).remove(self._stroke)
            if not self.project.strokes.get(self.current_frame):
                self.project.strokes.pop(self.current_frame, None)
            self.project.overlay_strokes.append(self._stroke)
            self._overlay_active = None
        self._dst = self._fit()
        self._active = None
        self._rendered = 0
        self._overlay_rendered = 0
        self._smooth_pos = QPointF(n.x(), n.y())
        self._ensure_active()
        self._push_draw_cursor()
        self.update()

    def _move(self, pos: QPointF, pressure: float) -> None:
        """Appends new sample point to the active stroke.

        When lazy mouse (smoothing) is active, the written point trails the real
        cursor: it is pulled toward the previous point by `lazy_strength`, so a
        higher % produces a smoother, more stabilized stroke (like Photoshop /
        Krita stabilizers)."""
        if not self._drawing or self._stroke is None:
            return
        n = self._to_norm(pos)
        if n is None:
            return
        if self._smooth_pos is None:
            _last = self._stroke.points[-1]
            self._smooth_pos = QPointF(_last.x, _last.y)
        strength = min(max(float(getattr(self, "lazy_strength", 0.0)), 0.0), 1.0)
        if strength > 0.0:
            # effective intensity = strength * 0.9, then doubled (2x stronger);
            # capped so even 100% never fully freezes the line
            eff = min(strength * 0.9 * 2.0, 0.95)
            k = 1.0 - eff
            sp = self._smooth_pos
            self._smooth_pos = QPointF(
                sp.x() + (n.x() - sp.x()) * k,
                sp.y() + (n.y() - sp.y()) * k,
            )
            n = self._smooth_pos
        last = self._stroke.points[-1]
        dx, dy = n.x() - last.x, n.y() - last.y
        if (dx * dx + dy * dy) < 1e-8:
            return
        self._stroke.points.append(Point(n.x(), n.y(), pressure))
        self._ensure_active()
        self.update()

    def _end(self) -> None:
        """Finalizes current stroke by merging it into the committed cache (no rebuild)."""
        if not self._drawing:
            return
        self._pop_draw_cursor()
        s = self._stroke
        self._drawing = False
        self._stroke = None
        self._smooth_pos = None
        if s is not None:
            if self.overlay_draw:
                # Full rebuild of the always-visible layer (few strokes, cheap)
                # keeps count/skip logic simple and correct.
                self._overlay_img = None
                self._overlay_n = 0
                self._overlay_active = None
                self._overlay_rendered = 0
                self._ensure_overlay_cache()
            elif self._committed is not None:
                cp = QPainter(self._committed)
                if s.eraser:
                    # Clear exactly the eraser geometry; compositing the transparent
                    # active layer with CompositionMode_Clear would wipe the whole
                    # committed cache (Clear ignores source alpha).
                    cp.setRenderHint(QPainter.RenderHint.Antialiasing, bool(getattr(self, "antialias", True)))
                    cp.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
                    self._stroke_geometry(cp, s, self._dst, QColor(0, 0, 0, 255))
                elif self._active is not None:
                    cp.setOpacity(min(max(float(s.opacity), 0.0), 1.0))
                    cp.drawImage(0, 0, self._active)
                cp.end()
                self._n_committed += 1
        self._active = None
        self._overlay_active = None
        self._rendered = 0
        self._overlay_rendered = 0
        self.strokeFinished.emit()

    # -----------------------------------------------------------------------
    # Middle-Click Timeline Scrubbing Handlers
    # -----------------------------------------------------------------------
    def _start_scrub(self, x: float) -> None:
        self._middle_scrub = True
        self._middle_last_x = QCursor.pos().x()
        self._scrub_acc = 0.0
        self.setCursor(Qt.CursorShape.SizeHorCursor)
        self._scrub_timer.start()

    def _stop_scrub(self) -> None:
        if self._middle_scrub:
            self._middle_scrub = False
            self._scrub_timer.stop()
            self._scrub_acc = 0.0
            self._apply_brush_cursor()

    def _scrub_poll(self) -> None:
        """Polled while middle-scrub is active: reads the live global cursor and
        steps frames. Polling (rather than mouseMoveEvent) keeps scrubbing smooth
        across multiple monitors, even when the wrapped cursor leaves this widget."""
        if not self._middle_scrub:
            self._scrub_timer.stop()
            return
        self._scrub_move(QCursor.pos().x())

    def _scrub_move(self, _x: float) -> None:
        gp = QCursor.pos()
        gx = gp.x()

        # dx is the REAL physical mouse travel since the last update
        dx = gx - self._middle_last_x
        self._middle_last_x = gx

        # Wrap across the WHOLE virtual desktop (all monitors side by side), so a
        # middle-scrub drag can keep going forever: reaching the far right of the
        # rightmost monitor jumps to the far left of the leftmost monitor (and
        # vice-versa), regardless of how many screens are in between.
        vge = QGuiApplication.primaryScreen().virtualGeometry()
        left, right = vge.left(), vge.right()
        if gx >= right and dx > 0:
            nw = left + 1
            QCursor.setPos(nw, gp.y())
            self._middle_last_x = nw
        elif gx <= left and dx < 0:
            nw = right - 1
            QCursor.setPos(nw, gp.y())
            self._middle_last_x = nw

        step = 8.0  # Pixels per frame step
        if QApplication.keyboardModifiers() & Qt.KeyboardModifier.ControlModifier:
            step *= 5.0  # Ctrl = fine scrubbing (5x more pixels per frame)
        self._scrub_acc += dx / step
        frames = int(self._scrub_acc)
        if frames:
            self._scrub_acc -= frames
            self.frameDelta.emit(frames)

    # -----------------------------------------------------------------------
    # Mouse & Tablet Input Events
    # -----------------------------------------------------------------------
    # -----------------------------------------------------------------------
    # Viewport Zoom & Pan (shared by mouse and stylus input paths)
    # -----------------------------------------------------------------------
    def _reset_view(self) -> None:
        """Restores fit-to-window zoom/pan."""
        self._zooming = False
        self._panning = False
        self._gesture_btn = None
        self._gesture_moved = False
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self.flip_h: bool = False
        self.flip_v: bool = False
        self.unsetCursor()
        self._apply_brush_cursor()
        self.update()

    def _reset_zoom(self) -> None:
        """Restores fit-to-window zoom, keeping the current pan offset."""
        self._zooming = False
        self._gesture_moved = False
        self._zoom = 1.0
        self.unsetCursor()
        self._apply_brush_cursor()
        self.update()

    def _reset_pan(self) -> None:
        """Recenters the pan offset, keeping the current zoom."""
        self._panning = False
        self._gesture_moved = False
        self._pan = QPointF(0.0, 0.0)
        self.unsetCursor()
        self._apply_brush_cursor()
        self.update()

    def _begin_zoom(self, y: float, btn: Qt.MouseButton) -> None:
        self._zooming = True
        self._gesture_btn = btn
        self._gesture_moved = False
        self._zoom_y0 = y
        self._zoom_start = self._zoom
        self.setCursor(Qt.CursorShape.SizeVerCursor)

    def _move_zoom(self, y: float) -> None:
        dy = y - self._zoom_y0
        if abs(dy) > 6.0:
            self._gesture_moved = True
        factor = 1.0 - dy * 0.005  # drag up = zoom in, down = zoom out
        self._zoom = min(8.0, max(0.25, self._zoom_start * factor))
        self.update()

    def _end_zoom(self) -> None:
        self._zooming = False
        self._gesture_btn = None
        self.unsetCursor()
        self._apply_brush_cursor()

    def _begin_pan(self, pos: QPointF, btn: Qt.MouseButton) -> None:
        self._panning = True
        self._gesture_btn = btn
        self._gesture_moved = False
        self._pan_pos = QPointF(pos)
        self._pan_start = QPointF(self._pan)
        self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def _move_pan(self, pos: QPointF) -> None:
        if (pos - self._pan_pos).manhattanLength() > 8.0:
            self._gesture_moved = True
        d = pos - self._pan_pos
        self._pan = QPointF(self._pan_start.x() + d.x(), self._pan_start.y() + d.y())
        self.update()

    def _end_pan(self) -> None:
        self._panning = False
        self._gesture_btn = None
        self.unsetCursor()
        self._apply_brush_cursor()

    def mousePressEvent(self, ev) -> None:
        # Fresh interaction: forget any drag distance from earlier gestures.
        # A true double-click skips this (Qt delivers DblClick instead of the
        # second press), so the guard below still sees the first tap.
        self._gesture_moved = False
        alt = bool(ev.modifiers() & Qt.KeyboardModifier.AltModifier)
        if alt and ev.button() == Qt.MouseButton.RightButton:
            self._begin_zoom(ev.position().y(), Qt.MouseButton.RightButton)
            ev.accept()
            return
        if alt and ev.button() == Qt.MouseButton.MiddleButton:
            self._begin_pan(ev.position(), Qt.MouseButton.MiddleButton)
            ev.accept()
            return
        if ev.button() == Qt.MouseButton.MiddleButton:
            if self._nav_mode:
                self._begin_pan(ev.position(), Qt.MouseButton.MiddleButton)
            else:
                self._start_scrub(ev.position().x())
            ev.accept()
            return
        if ev.button() == Qt.MouseButton.RightButton:
            if self._nav_mode:
                self._begin_zoom(ev.position().y(), Qt.MouseButton.RightButton)
            ev.accept()
            return
        if self._using_tablet:
            return
        if ev.button() == Qt.MouseButton.LeftButton:
            if alt or self._nav_mode:
                # Alt / View-nav reserve the left button for gestures and
                # reset double-clicks — never draws.
                ev.accept()
                return
            self._begin(ev.position(), 0.75)

    def mouseDoubleClickEvent(self, ev) -> None:
        """View nav resets: right = zoom, middle = pan, left = both.

        Guarded by _gesture_moved so a double-click right after an actual
        zoom/pan drag never wipes the view the user just adjusted.
        """
        btn = ev.button()
        alt = bool(ev.modifiers() & Qt.KeyboardModifier.AltModifier)
        if (self._nav_mode or alt) and not self._gesture_moved:
            if btn == Qt.MouseButton.RightButton:
                self._reset_zoom()
                ev.accept()
                return
            if btn == Qt.MouseButton.MiddleButton:
                self._reset_pan()
                ev.accept()
                return
            if btn == Qt.MouseButton.LeftButton:
                self._reset_view()
                ev.accept()
                return
        ev.ignore()

    def mouseMoveEvent(self, ev) -> None:
        if self._zooming:
            self._move_zoom(ev.position().y())
            ev.accept()
            return
        if self._panning:
            self._move_pan(ev.position())
            ev.accept()
            return
        if self._middle_scrub:
            self._scrub_move(ev.position().x())
            ev.accept()
            return
        if self._using_tablet:
            return
        if self._drawing and (ev.buttons() & Qt.MouseButton.LeftButton):
            self._move(ev.position(), 0.75)

    def mouseReleaseEvent(self, ev) -> None:
        if self._zooming and ev.button() == self._gesture_btn:
            self._end_zoom()
            ev.accept()
            return
        if self._panning and ev.button() == self._gesture_btn:
            self._end_pan()
            ev.accept()
            return
        if ev.button() == Qt.MouseButton.MiddleButton:
            self._stop_scrub()
            ev.accept()
            return
        if ev.button() == Qt.MouseButton.RightButton:
            ev.accept()
            return
        if self._using_tablet:
            return
        if ev.button() == Qt.MouseButton.LeftButton:
            self._end()

    def wheelEvent(self, ev: QWheelEvent) -> None:
        """Mouse scroll wheel steps frames forward/backward."""
        dy = ev.angleDelta().y()
        if dy == 0:
            dx = ev.angleDelta().x()
            if dx:
                self.frameDelta.emit(1 if dx > 0 else -1)
            ev.accept()
            return
        self.frameDelta.emit(-1 if dy > 0 else 1)
        ev.accept()

    def tabletEvent(self, ev: QTabletEvent) -> None:
        """Wacom / Graphics Stylus tablet handler with high-precision pressure and eraser end detection.

        Tool policy: the user's selected tool always wins. Only physical contact
        with the stylus eraser end temporarily switches to eraser (restored on
        release). Hovering never switches tools or claims input, so the mouse
        keeps working after the pen has been near the tablet.
        """
        pressure = eval_pressure_curve(self.pressure_curve, float(ev.pressure()))
        eraser = ev.pointerType() == QPointingDevice.PointerType.Eraser
        t = ev.type()
        btn = ev.button()
        held = ev.buttons()
        alt = bool(ev.modifiers() & Qt.KeyboardModifier.AltModifier)

        def is_middle() -> bool:
            return bool((btn | held) & Qt.MouseButton.MiddleButton)

        def is_right() -> bool:
            return bool((btn | held) & Qt.MouseButton.RightButton)

        if t == QTabletEvent.Type.TabletMove and not held and not self._drawing and not self._middle_scrub:
            # Proximity hover only — don't latch tablet mode (would block mouse).
            ev.accept()
            return

        self._using_tablet = True

        if t == QTabletEvent.Type.TabletPress:
            # Alt / View-nav + double left-tap (pen nib) resets the view —
            # timed manually since tablet events carry no DblClick type.
            # Right/middle are reserved for zoom/pan and never trigger one.
            now = time.monotonic()
            quick = (
                (alt or self._nav_mode)
                and btn == Qt.MouseButton.LeftButton
                and btn == self._alt_tap_last_btn
                and not self._drawing
                and (now - self._alt_tap_last_t) * 1000.0 <= QApplication.doubleClickInterval()
                and (ev.position() - self._alt_tap_last_pos).manhattanLength() < 8.0
            )
            self._alt_tap_last_btn = btn if alt else None
            self._alt_tap_last_t = now if (alt and btn != Qt.MouseButton.NoButton) else 0.0
            self._alt_tap_last_pos = QPointF(ev.position())
            if quick:
                self._reset_view()
                ev.accept()
                return
            if alt or self._nav_mode:
                if is_right():
                    self._begin_zoom(ev.position().y(), Qt.MouseButton.RightButton)
                elif is_middle():
                    self._begin_pan(ev.position(), Qt.MouseButton.MiddleButton)
                ev.accept()
                return
            if is_middle():
                self._start_scrub(ev.position().x())
                ev.accept()
                return
            if is_right():
                ev.accept()
                return
            if eraser:
                if not self._tablet_eraser:
                    self._tablet_eraser = True
                    self._pre_erase_tool = self.tool
                    self.toolFromTablet.emit("eraser")
            else:
                self._tablet_eraser = False
            # eraser=None lets _begin derive from the selected tool, so a manual
            # eraser choice is respected when drawing with the pen's front end.
            self._begin(ev.position(), pressure, eraser=eraser or None)
            ev.accept()
        elif t == QTabletEvent.Type.TabletMove:
            if self._zooming:
                self._move_zoom(ev.position().y())
                ev.accept()
                return
            if self._panning:
                self._move_pan(ev.position())
                ev.accept()
                return
            if self._middle_scrub or is_middle():
                self._scrub_move(ev.position().x())
                ev.accept()
                return
            if self._drawing and not is_right() and not is_middle():
                self._move(ev.position(), pressure)
            ev.accept()
        elif t == QTabletEvent.Type.TabletRelease:
            if self._zooming and btn == self._gesture_btn:
                self._end_zoom()
                QTimer.singleShot(80, lambda: setattr(self, "_using_tablet", False))
                ev.accept()
                return
            if self._panning and btn == self._gesture_btn:
                self._end_pan()
                QTimer.singleShot(80, lambda: setattr(self, "_using_tablet", False))
                ev.accept()
                return
            if is_middle() or self._middle_scrub:
                self._stop_scrub()
                ev.accept()
                QTimer.singleShot(80, lambda: setattr(self, "_using_tablet", False))
                return
            if self._drawing:
                self._end()
            if eraser and self._tablet_eraser:
                self.toolFromTablet.emit(self._pre_erase_tool or "pen")
                self._pre_erase_tool = None
                self._tablet_eraser = False
            QTimer.singleShot(80, lambda: setattr(self, "_using_tablet", False))
            ev.accept()
        else:
            ev.ignore()


# ===========================================================================
# 8. VIDEO EXPORT ENGINE
# ===========================================================================

def render_annotations_on_bgr(bgr: np.ndarray, strokes: list[Stroke], antialias: bool = True, notes_opacity: float = 1.0) -> np.ndarray:
    """Renders vector stroke annotations directly on an OpenCV BGR frame array with alpha blending."""
    h, w = bgr.shape[:2]
    img = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, bool(antialias))
    r = QRectF(0, 0, w, h)

    # Create a minimal canvas-like object with the correct page scale for export.
    # The page space is normalized (0-1) and should map 1:1 to the frame pixels.
    class _ExportCanvas:
        _zoom = 1.0
        _pan = QPointF(0.0, 0.0)
        project = type('obj', (object,), {'width': w, 'height': h})()
        
        def _fit(self) -> QRectF:
            return QRectF(0, 0, w, h)
        
        def _fit_base_width(self) -> float:
            return float(w)
        
        def _page_scale(self, rect: QRectF) -> float:
            return rect.width() / w if w > 0 else 1.0

        flip_h = False
        flip_v = False

        # Delegate to the real Canvas implementations
        def _norm_to_screen(self, pt, r):
            return Canvas._norm_to_screen(self, pt, r)

        def _stroke_geometry(self, p, s, r, col, seg_from=1):
            return Canvas._stroke_geometry(self, p, s, r, col, seg_from)
        
        def _soft_stroke(self, p, s, r, col, seg_from=1):
            return Canvas._soft_stroke(self, p, s, r, col, seg_from)

    dummy = _ExportCanvas()
    dummy.antialias = bool(antialias)

    for s in strokes:
        Canvas._paint_stroke(dummy, p, s, r)
    p.end()

    ptr = img.bits()
    arr = np.frombuffer(ptr, dtype=np.uint8).reshape((h, w, 4)).copy()
    overlay_bgra = arr
    alpha = overlay_bgra[:, :, 3:4].astype(np.float32) / 255.0
    # Apply global notes opacity (canvas slider) as extra alpha multiplier
    notes_opacity = float(max(0.0, min(1.0, notes_opacity)))
    if notes_opacity < 0.995:
        alpha = alpha * notes_opacity
        # bgr_o is premultiplied — scale RGB by same factor to keep premultiplication correct
        overlay_bgra[:, :, 0:3] = (overlay_bgra[:, :, 0:3].astype(np.float32) * notes_opacity).astype(np.uint8)
        bgr_o = overlay_bgra[:, :, 0:3].astype(np.float32)
    else:
        bgr_o = overlay_bgra[:, :, 0:3].astype(np.float32)
    # overlay is premultiplied: out = bgr*(1-alpha) + bgr_o
    out = bgr.astype(np.float32) * (1.0 - alpha) + bgr_o
    return np.clip(out, 0, 255).astype(np.uint8)


def _fade_bgr(frame_shape, fade_hex: str) -> np.ndarray:
    """Solid BGR image of fade_color for clip-opacity blending."""
    c = QColor(fade_hex)
    b, g, r = c.blue(), c.green(), c.red()
    h, w = frame_shape[:2]
    arr = np.empty((h, w, 3), dtype=np.uint8)
    arr[:, :] = (b, g, r)
    return arr


class ExportWorker(QThread):
    """
    Background worker thread that composites annotations frame-by-frame
    and pipes raw video frames directly into an FFmpeg subprocess for H.264/AAC encoding.
    """
    progress = Signal(int)
    failed = Signal(str)
    finished_ok = Signal(str)

    def __init__(self, video_path: str, project: Project, dest: str, export_audio: bool = True, antialias: bool = True, strokes_snapshot: dict | None = None, overlay_snapshot: list | None = None, clip_opacity: float = 1.0, fade_color: str = "#ffffff", notes_opacity: float = 1.0, start_frame: int = 0, end_frame: int | None = None, cuts: list[tuple[int, int]] | None = None) -> None:
        super().__init__()
        self.video_path = video_path
        self.project = project
        self.dest = dest
        self.export_audio = export_audio
        self.antialias = antialias
        self._strokes_snapshot = strokes_snapshot
        self._overlay_snapshot = overlay_snapshot
        self.clip_opacity = float(max(0.0, min(1.0, clip_opacity)))
        self.fade_color = str(fade_color or "#ffffff")
        self.notes_opacity = float(max(0.0, min(1.0, notes_opacity)))
        self.start_frame = max(0, int(start_frame))
        self.end_frame = int(end_frame) if end_frame is not None else None
        self.cuts = [(int(a), int(b)) for a, b in cuts] if cuts else None

    def _encode(self, w: int, h: int, fps: float, with_audio: bool) -> tuple[int, str]:
        cap = VideoReader()
        try:
            cap.open(self.video_path)
        except Exception:
            return 1, "Could not open source media."
        last_avail = max(int(self.project.frame_count or cap.count or 1) - 1, 0)
        if self.cuts:
            segments = [(max(0, min(a, last_avail)), max(max(0, min(a, last_avail)), min(b, last_avail))) for a, b in self.cuts]
        else:
            start = min(self.start_frame, last_avail)
            end = last_avail if self.end_frame is None else max(start, min(self.end_frame, last_avail))
            segments = [(start, end)]
        total = max(1, sum(b - a + 1 for a, b in segments))
        # Non-linear multi-cut sequences cannot use a single linear audio stream
        if len(segments) > 1:
            with_audio = False

        vcodec = [
            "-c:v", "libx264", "-preset", "medium", "-crf", "16",
            "-pix_fmt", "yuv420p", "-g", "48", "-keyint_min", "1",
        ]
        if Path(self.dest).suffix.lower() == ".mov":
            vcodec += ["-movflags", "+faststart"]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        ffmpeg_bin = get_ffmpeg_path()
        cmd = [
            ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-nostats", "-y",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-",
        ]
        if with_audio:
            s0, e0 = segments[0]
            audio_seek: list[str] = []
            if s0 > 0 or e0 < last_avail:
                audio_seek = ["-ss", f"{s0 / max(fps, 0.001):.6f}", "-t", f"{total / max(fps, 0.001):.6f}"]
            cmd += [*audio_seek, "-i", self.video_path, *vcodec, "-map", "0:v:0", "-map", "1:a?",
                    "-c:a", "aac", "-b:a", "192k", "-shortest", self.dest]
        else:
            cmd += [*vcodec, self.dest]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=flags,
        )
        written = 0
        self.progress.emit(1)
        try:
            assert proc.stdin is not None
            for seg_a, seg_b in segments:
                for i in range(seg_a, seg_b + 1):
                    frame = cap.frame(i)
                    if frame is None:
                        continue
                    if frame.shape[1] != w or frame.shape[0] != h:
                        frame = cv2.resize(frame, (w, h), interpolation=cv2.INTER_AREA)
                    # Apply clip opacity vs fade_color (matches Canvas.paintEvent fillRect+setOpacity)
                    if self.clip_opacity < 0.995:
                        fc = QColor(self.fade_color)
                        fb, fg, fr = fc.blue(), fc.green(), fc.red()
                        frame = (frame.astype(np.float32) * self.clip_opacity + np.array([fb, fg, fr], dtype=np.float32) * (1.0 - self.clip_opacity)).astype(np.uint8)
                    strokes = self._strokes_snapshot.get(i, []) if self._strokes_snapshot is not None else self.project.strokes.get(i, [])
                    if strokes:
                        frame = render_annotations_on_bgr(frame, strokes, antialias=self.antialias, notes_opacity=self.notes_opacity)
                    overlay = self._overlay_snapshot if self._overlay_snapshot is not None else self.project.overlay_strokes
                    if overlay:
                        frame = render_annotations_on_bgr(frame, overlay, antialias=self.antialias, notes_opacity=self.notes_opacity)
                    proc.stdin.write(np.ascontiguousarray(frame).tobytes())
                    written += 1
                    self.progress.emit(min(99, 1 + int(written / max(total, 1) * 98)))
            proc.stdin.close()
            err = proc.stderr.read() if proc.stderr else b""
            proc.wait()
            return proc.returncode, (err or b"").decode(errors="ignore")
        except Exception as e:
            try:
                proc.kill()
            except Exception:
                pass
            return 1, str(e)
        finally:
            cap.close()

    def run(self) -> None:
        probe = VideoReader()
        try:
            _n, native_fps, w, h = probe.open(self.video_path)
        except Exception:
            self.failed.emit("Could not open source media.")
            return
        probe.close()
        # Honour a user frame-rate override (and image sequences, which have none)
        fps = float(self.project.fps or native_fps or 24.0)
        if is_sequence_path(self.video_path) or getattr(self.project, "fps_override", None):
            self.export_audio = False
        if w % 2:
            w -= 1
        if h % 2:
            h -= 1
        code, err = self._encode(w, h, fps, with_audio=self.export_audio)
        if code != 0 and self.export_audio:
            code, err = self._encode(w, h, fps, with_audio=False)
        if code != 0:
            self.failed.emit(err[-800:] or "ffmpeg failed")
            return
        self.progress.emit(100)
        self.finished_ok.emit(self.dest)


# ===========================================================================
# 9. MAIN APPLICATION WINDOW (MainWindow)
# ===========================================================================

class QueueList(QListWidget):
    """Shot list: Delete removes entries, internal drag & drop reorders them."""

    deleteRequested = Signal()
    rowsMoved = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)

    def event(self, ev) -> bool:
        if ev.type() == QEvent.Type.ShortcutOverride and ev.key() == Qt.Key.Key_Delete:
            ev.accept()
            return True
        return super().event(ev)

    def keyPressEvent(self, ev) -> None:
        if ev.key() == Qt.Key.Key_Delete:
            self.deleteRequested.emit()
            ev.accept()
            return
        super().keyPressEvent(ev)

    def dropEvent(self, ev) -> None:
        super().dropEvent(ev)
        if ev.isAccepted():
            self.rowsMoved.emit()


class _PipPaintShim:
    """Minimal Canvas-like provider so Canvas stroke painters work off-canvas
    (same delegation trick as the export renderer)."""

    antialias = True

    def __init__(self, r: QRectF, native_w: float, native_h: float):
        self._zoom = 1.0
        self._pan = QPointF(0.0, 0.0)
        self.flip_h: bool = False
        self.flip_v: bool = False
        self.project = type("obj", (object,), {"width": int(native_w), "height": int(native_h)})()
        self._r = QRectF(r)
        self._native_w = float(max(native_w, 1))

    def _fit(self) -> QRectF:
        return QRectF(self._r)

    def _fit_base_width(self) -> float:
        return self._native_w

    def _page_scale(self, rect: QRectF) -> float:
        return rect.width() / self._native_w if self._native_w > 0 else 1.0

    def _stroke_geometry(self, p: QPainter, s: Stroke, r: QRectF, col: QColor, seg_from: int = 1) -> None:
        Canvas._stroke_geometry(self, p, s, r, col, seg_from)

    def _soft_stroke(self, p: QPainter, s: Stroke, r: QRectF, col: QColor, seg_from: int = 1) -> None:
        Canvas._soft_stroke(self, p, s, r, col, seg_from)


class PipWindow(QWidget):
    """Frameless always-on-top mini player.

    - Mirrors the video WITH annotations (same stroke engine as the canvas)
    - Shows only the timeline slider + frame/time readout (always visible)
    - ALL app shortcuts work here (replicated as widget-scope shortcuts)
    - Floating pen button toggles draw-over-video mode (strokes land on the
      current frame of the same project, autosaved like normal notes)
    """

    _RESIZE_MARGIN = 8
    _EDGE_CURSORS = {
        "tl": Qt.CursorShape.SizeFDiagCursor, "br": Qt.CursorShape.SizeFDiagCursor,
        "tr": Qt.CursorShape.SizeBDiagCursor, "bl": Qt.CursorShape.SizeBDiagCursor,
        "l": Qt.CursorShape.SizeHorCursor,  "r": Qt.CursorShape.SizeHorCursor,
        "t": Qt.CursorShape.SizeVerCursor,  "b": Qt.CursorShape.SizeVerCursor,
    }

    def __init__(self, main_win: "MainWindow"):
        super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.main_win = main_win
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setMouseTracking(True)
        self.setTabletTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.resize(480, 270)
        self.setMinimumSize(240, 160)
        self._drag_pos = None
        self._resize_edge = None
        self._resize_geo = None
        self._resize_start = None
        self._mouse_inside = False
        # drawing state
        self._draw_mode = False
        self._stroke: Stroke | None = None
        self._temp_eraser = False
        self._dst = QRectF()
        # layered renderer caches
        self._video_key = None
        self._video_img: QImage | None = None
        self._ink: QImage | None = None          # committed strokes layer
        self._ink_key = None
        self._ink_painted = 0                    # strokes successfully painted into _ink
        self._active: QImage | None = None       # in-progress stroke layer
        self._n_rend = 0
        self._marks_tick = 0
        self._last_frame = -1
        self._last_tool = None
        self._scrub_x = None
        self._scrub_frame = 0
        # view navigation — mirrors the main canvas (shared _zoom/_pan):
        # Alt+Right-drag zoom, Alt+Middle-drag pan, Alt+dbl-click reset
        self._zooming = False
        self._panning = False
        self._zoom_y0 = 0.0
        self._zoom_start = 1.0
        self._pan_pos = QPointF(0.0, 0.0)
        self._pan_start = QPointF(0.0, 0.0)
        self._gesture_btn: Qt.MouseButton | None = None
        self._gesture_moved = False
        self._alt_tap_last_t = 0.0
        self._alt_tap_last_pos = QPointF(0.0, 0.0)
        self._alt_tap_last_btn: Qt.MouseButton | None = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self._label = QLabel(self)
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._label.setStyleSheet("background:#0f0f12;")
        self._label.setMouseTracking(True)
        lay.addWidget(self._label)

        # --- exit button (top-right, hover) ---------------------------------
        self._btn = QPushButton(self)
        self._btn.setFixedSize(28, 28)
        self._btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn.setIcon(make_tool_icon("pip", True))
        self._btn.setIconSize(QSize(18, 18))
        self._btn.setToolTip("Exit PiP — back to InkIt")
        self._btn.setStyleSheet(
            "QPushButton { background:#2a2a30; border:1px solid #3a3a42; border-radius:14px; }"
            " QPushButton:hover { background:#3d5afe; border-color:#3d5afe; }"
        )
        self._btn.clicked.connect(self._exit)

        # --- floating pen button (right edge below exit) ---------------------
        self._pen_btn = QPushButton(self)
        self._pen_btn.setFixedSize(28, 28)
        self._pen_btn.setCheckable(True)
        self._pen_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._pen_btn.setIcon(self._pen_icon())
        self._pen_btn.setIconSize(QSize(16, 16))
        self._pen_btn.setToolTip("Pen — draw notes straight onto the PiP video")
        self._pen_btn.setStyleSheet(
            "QPushButton { background:#2a2a30; border:1px solid #3a3a42; border-radius:14px; }"
            " QPushButton:hover { background:#35353c; }"
            " QPushButton:checked { background:#3d5afe; border-color:#3d5afe; }"
        )
        self._pen_btn.toggled.connect(self._set_draw_mode)

        # --- timeline bar (bottom, always visible): slider + frame readout ---
        self._bar = QWidget(self)
        self._bar.setObjectName("pipBar")
        self._bar.setStyleSheet(
            "#pipBar { background:#e6111114; border-radius:6px; }"
            " QLabel { color:#eeeeee; font-size:11px; background:transparent; }"
        )
        bl = QHBoxLayout(self._bar)
        bl.setContentsMargins(10, 4, 10, 4)
        bl.setSpacing(8)
        self.slider = TimelineSlider(Qt.Orientation.Horizontal)
        self.slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.slider.setToolTip("Scrub timeline")
        self.slider.valueChanged.connect(self._scrub_to)
        self.lbl_time = QLabel("—")
        self.lbl_time.setMinimumWidth(96)
        self.lbl_time.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bl.addWidget(self.slider, 1)
        bl.addWidget(self.lbl_time)

        self._grip = QSizeGrip(self)
        self._grip.setFixedSize(16, 16)
        self._grip.raise_()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._update_frame)
        self._timer.setInterval(33)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._install_shortcuts()

    # -- helpers -----------------------------------------------------------

    def _install_shortcuts(self) -> None:
        """Replicates every main-window action (incl. user-customized keys) as
        widget-scope shortcuts so full app navigation works inside PiP."""
        try:
            acts = dict(getattr(self.main_win, "_actions", {}) or {})
        except Exception:
            acts = {}
        for key, act in acts.items():
            try:
                seq = act.shortcut()
                if seq.isEmpty():
                    continue
                sc = QShortcut(seq, self)
                sc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
                sc.activated.connect(act.trigger)
            except Exception:
                continue

    def _pen_icon(self) -> QIcon:
        f = ICONS_DIR / "pen.png"
        if f.is_file():
            return QIcon(str(f))
        pm = QPixmap(64, 64)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor("#e8eaf0"), 5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawLine(QPointF(18, 46), QPointF(44, 20))
        p.drawLine(QPointF(44, 20), QPointF(50, 26))
        p.drawLine(QPointF(50, 26), QPointF(24, 52))
        p.setBrush(QColor("#ffcc00"))
        p.setPen(Qt.PenStyle.NoPen)
        pts = QPolygonF([QPointF(18, 46), QPointF(24, 52), QPointF(14, 56)])
        p.drawPolygon(pts)
        p.end()
        return QIcon(pm)

    def _exit(self):
        self._set_draw_mode(False)
        if self.main_win and hasattr(self.main_win, "btn_pip"):
            self.main_win.btn_pip.setChecked(False)
        self.hide()
        if self.main_win:
            self.main_win.show()
            self.main_win.raise_()
            self.main_win.activateWindow()

    def _set_draw_mode(self, on: bool) -> None:
        self._draw_mode = bool(on)
        self._pen_btn.blockSignals(True)
        self._pen_btn.setChecked(self._draw_mode)
        self._pen_btn.blockSignals(False)
        self._finish_stroke(cancel=True)
        if self._draw_mode:
            self.setCursor(Qt.CursorShape.CrossCursor)
            self._pen_btn.show()
            try:
                self.main_win.statusBar().showMessage(
                    "PiP pen ON — draw on the mini player · Right-drag erases · Toggle off to move the window",
                    4000,
                )
            except Exception:
                pass
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
            if not self.underMouse():
                self._pen_btn.hide()

    def _media_size(self) -> tuple[int, int]:
        mw = self.main_win
        img = getattr(mw.canvas, "image", None)
        if img is not None and not img.isNull():
            return img.width(), img.height()
        return int(mw.project.width or 16), int(mw.project.height or 9)

    def _update_content_rect(self) -> QRectF:
        """Letterboxed video area inside this window (zoom=1 mapping like Canvas)."""
        iw, ih = self._media_size()
        wr = self.rect()
        scale = min(wr.width() / max(iw, 1), wr.height() / max(ih, 1))
        w, h = iw * scale, ih * scale
        x = wr.x() + (wr.width() - w) / 2
        y = wr.y() + (wr.height() - h) / 2
        new = QRectF(x, y, w, h)
        if new != self._dst:
            self._dst = new
            self._video_key = None
            self._ink_key = None
            self._ink = None
            self._ink_painted = 0
            self._active = None
            self._n_rend = 0
        return self._dst

    def _to_norm(self, pos: QPointF) -> QPointF | None:
        r = self._dst
        if r.isEmpty():
            return None
        nx = min(max((pos.x() - r.x()) / r.width(), 0.0), 1.0)
        ny = min(max((pos.y() - r.y()) / r.height(), 0.0), 1.0)
        return QPointF(nx, ny)

    def _layer_size(self) -> QSize:
        return QSize(max(2, int(round(self._dst.width()))), max(2, int(round(self._dst.height()))))

    # -- navigation ---------------------------------------------------------

    def _begin_scrub(self, x: float) -> None:
        """Middle-drag timeline scrubbing, same idea as the main canvas."""
        self._finish_stroke(cancel=True)
        self._scrub_x = float(x)
        try:
            self._scrub_frame = int(self.main_win.canvas.current_frame)
        except Exception:
            self._scrub_frame = 0

    def _move_scrub(self, x: float) -> None:
        if self._scrub_x is None:
            return
        mw = self.main_win
        n = max(int(mw.project.frame_count) - 1, 0)
        target = int(self._scrub_frame + round((float(x) - self._scrub_x) / 4.0))
        self._scrub_to(min(max(target, 0), n))

    def _end_scrub(self) -> None:
        self._scrub_x = None

    # -- frameless edge/corner resizing ------------------------------------

    def _edge_at(self, pos) -> str:
        """Which resize edge/corner the cursor sits on ('' = none)."""
        w, h = self.width(), self.height()
        m = self._RESIZE_MARGIN
        x, y = float(pos.x()), float(pos.y())
        left = x <= m
        right = x >= w - m
        top = y <= m
        bottom = y >= h - m
        if left and top:
            return "tl"
        if right and top:
            return "tr"
        if left and bottom:
            return "bl"
        if right and bottom:
            return "br"
        if left:
            return "l"
        if right:
            return "r"
        if top:
            return "t"
        if bottom:
            return "b"
        return ""

    def _resize_from_global(self, gpos) -> None:
        gx, gy = gpos.x(), gpos.y()
        dx = gx - self._resize_start.x()
        dy = gy - self._resize_start.y()
        bx, by, bw, bh = self._resize_geo.getRect()
        minw = max(int(self.minimumWidth()), 240)
        minh = max(int(self.minimumHeight()), 160)
        e = self._resize_edge
        x, y, w, h = bx, by, bw, bh
        if "l" in e:
            w = bw - dx
            if w < minw:
                w = minw
            x = bx + bw - w
        if "r" in e:
            w = bw + dx
            if w < minw:
                w = minw
        if "t" in e:
            h = bh - dy
            if h < minh:
                h = minh
            y = by + bh - h
        if "b" in e:
            h = bh + dy
            if h < minh:
                h = minh
        self.setGeometry(x, y, w, h)

    # -- view navigation (Alt gestures — mirror the main canvas) ----------

    def _cv(self):
        return self.main_win.canvas

    def _fit_in_widget(self) -> QRectF:
        """Letterboxed video rect in THIS widget, with the shared zoom/pan
        applied exactly like Canvas._fit (zoom scales about the widget center,
        pan shifts that center)."""
        iw, ih = self._media_size()
        wr = self.rect()
        scale = min(wr.width() / max(iw, 1), wr.height() / max(ih, 1))
        w, h = iw * scale, ih * scale
        x = wr.x() + (wr.width() - w) / 2
        y = wr.y() + (wr.height() - h) / 2
        cv = self._cv()
        z, pan = float(cv._zoom), getattr(cv, "_pan", QPointF(0.0, 0.0))
        if z != 1.0 or not pan.isNull():
            c = QPointF(wr.center().x() + pan.x(), wr.center().y() + pan.y())
            w *= z
            h *= z
            x = c.x() - w / 2.0
            y = c.y() - h / 2.0
        return QRectF(x, y, w, h)

    def _reset_view(self) -> None:
        self._zooming = False
        self._panning = False
        self._gesture_btn = None
        self._gesture_moved = False
        cv = self._cv()
        cv._zoom = 1.0
        cv._pan = QPointF(0.0, 0.0)
        self._reset_view_cursor()
        self._present()

    def _reset_zoom(self) -> None:
        self._zooming = False
        self._gesture_moved = False
        self._cv()._zoom = 1.0
        self._reset_view_cursor()
        self._present()

    def _reset_pan(self) -> None:
        self._panning = False
        self._gesture_moved = False
        self._cv()._pan = QPointF(0.0, 0.0)
        self._reset_view_cursor()
        self._present()

    def _reset_view_cursor(self) -> None:
        self.setCursor(Qt.CursorShape.CrossCursor if self._draw_mode else Qt.CursorShape.ArrowCursor)

    def _begin_zoom(self, y: float, btn: Qt.MouseButton) -> None:
        cv = self._cv()
        self._zooming = True
        self._gesture_btn = btn
        self._gesture_moved = False
        self._zoom_y0 = y
        self._zoom_start = float(cv._zoom)
        self.setCursor(Qt.CursorShape.SizeVerCursor)

    def _move_zoom(self, y: float) -> None:
        cv = self._cv()
        dy = y - self._zoom_y0
        if abs(dy) > 6.0:
            self._gesture_moved = True
        factor = 1.0 - dy * 0.005  # drag up = zoom in, down = zoom out
        cv._zoom = min(8.0, max(0.25, self._zoom_start * factor))
        self._present(fast=True)

    def _end_zoom(self) -> None:
        self._zooming = False
        self._gesture_btn = None
        self._reset_view_cursor()

    def _begin_pan(self, pos: QPointF, btn: Qt.MouseButton) -> None:
        cv = self._cv()
        self._panning = True
        self._gesture_btn = btn
        self._gesture_moved = False
        self._pan_pos = QPointF(pos)
        self._pan_start = QPointF(cv._pan)
        self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def _move_pan(self, pos: QPointF) -> None:
        cv = self._cv()
        if (pos - self._pan_pos).manhattanLength() > 8.0:
            self._gesture_moved = True
        d = pos - self._pan_pos
        cv._pan = QPointF(self._pan_start.x() + d.x(), self._pan_start.y() + d.y())
        self._present(fast=True)

    def _end_pan(self) -> None:
        self._panning = False
        self._gesture_btn = None
        self._reset_view_cursor()

    def _sync_tool_ui(self) -> None:
        """Reflects pen/eraser tool changes (B/E shortcuts) in PiP."""
        try:
            tool = self.main_win.canvas.tool
        except Exception:
            return
        if tool == self._last_tool:
            return
        self._last_tool = tool
        if tool == "eraser":
            self._pen_btn.setStyleSheet(
                "QPushButton { background:#2a2a30; border:1px solid #3a3a42; border-radius:14px; }"
                " QPushButton:hover { background:#35353c; }"
                " QPushButton:checked { background:#ff9f43; border-color:#ff9f43; }"
            )
            hint = "Eraser active in PiP (E) — B switches back to pen · Right/barrel-top drags erase too"
        else:
            self._pen_btn.setStyleSheet(
                "QPushButton { background:#2a2a30; border:1px solid #3a3a42; border-radius:14px; }"
                " QPushButton:hover { background:#35353c; }"
                " QPushButton:checked { background:#3d5afe; border-color:#3d5afe; }"
            )
            hint = "Pen active in PiP (B)"
        try:
            self.main_win.statusBar().showMessage(hint, 2500)
        except Exception:
            pass

    def _scrub_to(self, v: int) -> None:
        mw = self.main_win
        if getattr(mw, "_maya_sync_guard", False):
            return
        try:
            mw.slider.setValue(int(v))
        except Exception:
            pass

    def wheelEvent(self, ev) -> None:
        if self._stroke is not None:
            ev.accept()
            return
        d = ev.angleDelta().y()
        if d:
            self.main_win._step(1 if d > 0 else -1)
            ev.accept()
            return
        super().wheelEvent(ev)

    def keyPressEvent(self, ev) -> None:
        if ev.key() == Qt.Key.Key_Escape:
            if self._draw_mode:
                self._set_draw_mode(False)
            else:
                self._exit()
            ev.accept()
            return
        super().keyPressEvent(ev)

    # -- drawing ------------------------------------------------------------

    def _begin_stroke(self, pos: QPointF, pressure: float, eraser: bool) -> None:
        if self._stroke is not None:
            return
        mw = self.main_win
        n = self._to_norm(pos)
        if n is None:
            return
        cv = mw.canvas
        self._stroke = Stroke(
            color=cv.color.name(QColor.NameFormat.HexRgb),
            base_width=cv._draw_width(),
            eraser=bool(eraser),
            opacity=float(getattr(cv, "pen_opacity", 1.0)),
            hardness=float(getattr(cv, "hardness", 1.0)),
            points=[Point(n.x(), n.y(), pressure)],
        )
        if getattr(cv, "overlay_draw", False):
            mw.project.overlay_strokes.append(self._stroke)
        else:
            mw.project.strokes_at(int(cv.current_frame)).append(self._stroke)
        self._active = None
        self._n_rend = 0

    def _move_stroke(self, pos: QPointF, pressure: float) -> None:
        s = self._stroke
        if s is None:
            return
        n = self._to_norm(pos)
        if n is None:
            return
        last = s.points[-1]
        dx, dy = n.x() - last.x, n.y() - last.y
        if (dx * dx + dy * dy) < 1e-8:
            return
        s.points.append(Point(n.x(), n.y(), pressure))

    def _finish_stroke(self, cancel: bool = False) -> None:
        s = self._stroke
        self._stroke = None
        self._temp_eraser = False
        self._active = None
        self._n_rend = 0
        # force a clean rebuild so pen strokes AND eraser cuts are baked in
        self._ink = None
        self._ink_key = None
        if s is None or cancel:
            return
        mw = self.main_win
        try:
            mw.canvas.update()
            mw._refresh_marks()
            mw._autosave_timer.start(250)
        except Exception:
            pass

    def _ensure_ink(self) -> None:
        """Committed-stroke layer for the current frame (rebuilt on change)."""
        mw = self.main_win
        cv = mw.canvas
        f = int(cv.current_frame)
        ls = self._layer_size()
        strokes = list(mw.project.strokes_at(f))
        if self._stroke is not None and strokes and strokes[-1] is self._stroke:
            strokes = strokes[:-1]
        aa = bool(getattr(cv, "antialias", True))
        total_pts = sum(len(s.points) for s in strokes)
        key = (id(mw.project), f, ls.width(), ls.height(), aa, len(strokes), total_pts)
        if self._ink is not None and self._ink.size() == ls and key == self._ink_key:
            return
        img = QImage(ls, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, aa)
        shim = _PipPaintShim(QRectF(0, 0, ls.width(), ls.height()), self._media_size()[0], self._media_size()[1])
        r = QRectF(0, 0, ls.width(), ls.height())
        painted = 0
        for s in strokes:
            try:
                Canvas._paint_stroke(shim, p, s, r)
                painted += 1
            except Exception:
                pass
        p.end()
        self._ink = img
        self._ink_painted = painted
        self._ink_key = key

    def _ensure_active_layer(self) -> None:
        """Paints only newly added points of the in-progress stroke."""
        s = self._stroke
        if s is None:
            return
        ls = self._layer_size()
        if self._active is None or self._active.size() != ls:
            img = QImage(ls, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(Qt.GlobalColor.transparent)
            self._active = img
            self._n_rend = 0
        pts = s.points
        if self._n_rend >= len(pts):
            return
        cv = self.main_win.canvas
        p = QPainter(self._active)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, bool(getattr(cv, "antialias", True)))
        shim = _PipPaintShim(QRectF(0, 0, ls.width(), ls.height()), self._media_size()[0], self._media_size()[1])
        r = QRectF(0, 0, ls.width(), ls.height())
        try:
            if s.eraser:
                p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
                Canvas._stroke_geometry(shim, p, s, r, QColor(0, 0, 0, 255), seg_from=self._n_rend)
            elif float(getattr(s, "hardness", 1.0)) < 0.995:
                p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Lighten)
                Canvas._soft_stroke(shim, p, s, r, QColor(s.color), seg_from=self._n_rend)
            else:
                col = QColor(s.color)
                col.setAlpha(255)
                Canvas._stroke_geometry(shim, p, s, r, col, seg_from=self._n_rend)
        except Exception:
            pass
        p.end()
        self._n_rend = len(pts)

    # -- presentation ---------------------------------------------------------

    def _video_image(self) -> QImage | None:
        mw = self.main_win
        f = int(mw.canvas.current_frame)
        ls = self._layer_size()
        key = (f, ls.width(), ls.height())
        if self._video_img is not None and self._video_key == key:
            return self._video_img
        bgr = self._current_bgr()
        img = None
        if bgr is not None:
            try:
                resized = cv2.resize(bgr, (ls.width(), ls.height()), interpolation=cv2.INTER_AREA)
                img = bgr_to_qimage(resized)
            except Exception:
                img = None
        if img is None:
            # no decoded media (e.g. empty state) — flat base keeps the layered
            # renderer (and live drawing feedback) fully functional
            img = QImage(ls, QImage.Format.Format_ARGB32_Premultiplied)
            img.fill(QColor("#0f0f12"))
        self._video_img = img
        self._video_key = key
        return self._video_img

    def _current_ink_for_display(self) -> QImage | None:
        """Committed ink with the in-progress stroke applied.

        Eraser strokes cut holes into a COPY of the committed layer (same
        technique as Canvas.paintEvent) so erasing shows up in real time.
        """
        self._ensure_ink()
        if self._ink is None:
            return None
        s = self._stroke
        if s is None or not s.eraser:
            return self._ink
        combined = QImage(self._ink)
        ls = self._layer_size()
        cp = QPainter(combined)
        cp.setRenderHint(QPainter.RenderHint.Antialiasing, bool(getattr(self.main_win.canvas, "antialias", True)))
        cp.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
        shim = _PipPaintShim(QRectF(0, 0, ls.width(), ls.height()), self._media_size()[0], self._media_size()[1])
        try:
            Canvas._stroke_geometry(shim, cp, s, QRectF(0, 0, ls.width(), ls.height()), QColor(0, 0, 0, 255))
        except Exception:
            pass
        cp.end()
        return combined

    def _build_display(self) -> QPixmap | None:
        mw = self.main_win
        cv = mw.canvas
        video = self._video_image()
        if video is None:
            return None
        f = int(cv.current_frame)
        has_strokes = any(bool(s.points) for s in mw.project.strokes_at(f))
        pm = QPixmap.fromImage(video)
        p = QPainter(pm)
        try:
            if bool(getattr(cv, "notes_visible", True)):
                ink = self._current_ink_for_display()
                op = float(min(max(float(getattr(cv, "notes_opacity", 1.0)), 0.0), 1.0))
                if ink is not None and self._stroke is not None and not self._stroke.eraser:
                    # pen: committed ink at notes opacity, live stroke at its own opacity
                    p.setOpacity(op)
                    p.drawImage(0, 0, ink)
                    self._ensure_active_layer()
                    if self._active is not None:
                        sop = float(min(max(float(self._stroke.opacity), 0.0), 1.0))
                        p.setOpacity(op * sop)
                        p.drawImage(0, 0, self._active)
                elif ink is not None:
                    p.setOpacity(op)
                    p.drawImage(0, 0, ink)
            # Always-visible overlay layer, drawn on top of the current frame's ink
            overlay = mw.project.overlay_strokes
            if overlay and bool(getattr(cv, "notes_visible", True)):
                shim = _PipPaintShim(QRectF(0, 0, pm.width(), pm.height()),
                                     self._media_size()[0], self._media_size()[1])
                p.setOpacity(float(min(max(float(getattr(cv, "notes_opacity", 1.0)), 0.0), 1.0)))
                for s in overlay:
                    if not s.points:
                        continue
                    Canvas._paint_stroke(shim, p, s, QRectF(0, 0, pm.width(), pm.height()))
                p.setOpacity(1.0)
        finally:
            p.end()
        # Drawings must never vanish from the PiP: if the pip's own stroke
        # compositor painted nothing for a frame that has strokes, mirror the
        # app canvas so the PiP always shows exactly what the app shows.
        if has_strokes and not getattr(self, "_ink_painted", 0) and not self._draw_mode:
            try:
                g = mw.canvas.grab()
                if not g.isNull():
                    return g
            except Exception:
                pass
        return pm

    def _draw_hud(self, p: QPainter, w: int, h: int) -> None:
        """Frame counter badge on the PiP video — always visible, top-left."""
        cv = self.main_win.canvas
        if not cv.frame_overlay_text:
            return
        f = p.font()
        f.setBold(True)
        f.setPointSize(max(11, int(h / 40)))
        p.setFont(f)
        text = cv.frame_overlay_text
        metrics = p.fontMetrics()
        pad = 10
        tw = metrics.horizontalAdvance(text) + pad * 2
        th = metrics.height() + pad
        box = QRectF(pad, pad, tw, th)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 140))
        p.drawRoundedRect(box, 4, 4)
        p.setPen(QColor("#eeeeee"))
        p.drawText(box, int(Qt.AlignmentFlag.AlignCenter), text)

    def _present(self, fast: bool = False) -> None:
        pm = self._build_display()
        if pm is None or pm.isNull():
            try:
                pm = self.main_win.canvas.grab()
                if pm.isNull():
                    return
            except Exception:
                return
        out = QPixmap(self._label.size())
        out.fill(QColor("#0f0f12"))
        p = QPainter(out)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, not fast)
        p.drawPixmap(self._fit_in_widget(), pm, pm.rect())
        self._draw_hud(p, out.width(), out.height())
        p.end()
        self._label.setPixmap(out)

    def _update_frame(self):
        mw = self.main_win
        if not mw or not mw.canvas:
            return
        if self._stroke is not None:
            return  # mid-stroke: mouse/tablet handlers drive presentation
        self._update_content_rect()
        self._sync_tool_ui()
        f = int(mw.canvas.current_frame)
        if f != self._last_frame:
            self._last_frame = f
            if self._draw_mode and self._stroke is None and mw.playing:
                pass  # frames advance under the pen — ink layer follows
        n = max(int(mw.project.frame_count) - 1, 0)
        self.slider.blockSignals(True)
        self.slider.setMaximum(n)
        self.slider.setValue(min(max(f, 0), n))
        self.slider.blockSignals(False)
        self.lbl_time.setText(mw.lbl_time.text())
        self._marks_tick += 1
        if self._marks_tick % 15 == 0:
            self.slider.set_marks(mw.project.annotated_frames())
        self._present()

    # -- events ---------------------------------------------------------------

    def enterEvent(self, ev):
        self._mouse_inside = True
        self._btn.show()
        self._btn.raise_()
        self._pen_btn.show()
        self._pen_btn.raise_()
        self._bar.show()
        self._bar.raise_()
        super().enterEvent(ev)

    def leaveEvent(self, ev):
        self._mouse_inside = False
        self._btn.hide()
        self._bar.hide()
        if not self._draw_mode:
            self._pen_btn.hide()
        super().leaveEvent(ev)

    def resizeEvent(self, ev):
        self._btn.move(self.width() - 34, 6)
        self._pen_btn.move(self.width() - 34, 40)
        self._bar.move(8, self.height() - 40)
        self._bar.resize(self.width() - 16, 32)
        if self._mouse_inside:
            self._bar.show()
        self._bar.raise_()
        if hasattr(self, "_grip"):
            self._grip.move(self.width() - 16, self.height() - 16)
            self._grip.raise_()
        self._video_key = None
        self._ink_key = None
        self._ink = None
        self._ink_painted = 0
        self._active = None
        self._n_rend = 0
        super().resizeEvent(ev)
        self._update_content_rect()
        self._present(fast=True)

    def mousePressEvent(self, ev):
        self.setFocus()
        self.activateWindow()
        pos = ev.position()
        if self._stroke is not None:
            ev.accept()
            return
        alt = bool(ev.modifiers() & Qt.KeyboardModifier.AltModifier)
        if alt and ev.button() == Qt.MouseButton.RightButton:
            self._begin_zoom(pos.y(), Qt.MouseButton.RightButton)
            ev.accept()
            return
        if alt and ev.button() == Qt.MouseButton.MiddleButton:
            self._begin_pan(pos, Qt.MouseButton.MiddleButton)
            ev.accept()
            return
        if ev.button() == Qt.MouseButton.MiddleButton:
            # middle-drag scrubs the timeline (works in and out of pen mode)
            self._begin_scrub(pos.x())
            ev.accept()
            return
        if self._draw_mode and self._dst.contains(pos):
            if alt:
                # Alt reserves the left button for the reset double-click
                ev.accept()
                return
            eraser_input = False
            try:
                pd = ev.pointingDevice()
                eraser_input = pd is not None and pd.pointerType() == QPointingDevice.PointerType.Eraser
            except Exception:
                pass
            eraser = eraser_input or (ev.button() == Qt.MouseButton.RightButton) or self.main_win.canvas.tool == "eraser"
            self._temp_eraser = eraser_input or ev.button() == Qt.MouseButton.RightButton
            self._begin_stroke(pos, 0.75, eraser)
            ev.accept()
            return
        edge = self._edge_at(pos) if not self._draw_mode else ""
        if edge and ev.button() == Qt.MouseButton.LeftButton and not alt:
            self._resize_edge = edge
            self._resize_geo = self.geometry()
            self._resize_start = ev.globalPosition().toPoint()
            self.setCursor(self._EDGE_CURSORS[edge])
            ev.accept()
            return
        if ev.button() == Qt.MouseButton.LeftButton and not alt:
            self._drag_pos = ev.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev):
        if self._resize_edge is not None and (ev.buttons() & Qt.MouseButton.LeftButton):
            self._resize_from_global(ev.globalPosition().toPoint())
            ev.accept()
            return
        if self._zooming:
            self._move_zoom(ev.position().y())
            ev.accept()
            return
        if self._panning:
            self._move_pan(ev.position())
            ev.accept()
            return
        if self._stroke is not None:
            self._move_stroke(ev.position(), 0.75)
            self._present(fast=True)
            ev.accept()
            return
        if self._scrub_x is not None:
            self._move_scrub(ev.position().x())
            ev.accept()
            return
        if self._drag_pos is not None and ev.buttons() & Qt.MouseButton.LeftButton:
            self.move(ev.globalPosition().toPoint() - self._drag_pos)
        if (
            self._stroke is None and self._resize_edge is None
            and not self._zooming and not self._panning and self._scrub_x is None
            and self._drag_pos is None and not ev.buttons()
        ):
            if self._draw_mode:
                self.setCursor(Qt.CursorShape.CrossCursor)
            else:
                e = self._edge_at(ev.position())
                self.setCursor(self._EDGE_CURSORS.get(e, Qt.CursorShape.ArrowCursor))
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        if self._zooming and ev.button() == self._gesture_btn:
            self._end_zoom()
            ev.accept()
            return
        if self._panning and ev.button() == self._gesture_btn:
            self._end_pan()
            ev.accept()
            return
        if self._stroke is not None:
            self._finish_stroke()
            self._present()
            ev.accept()
            return
        if ev.button() == Qt.MouseButton.MiddleButton and self._scrub_x is not None:
            self._end_scrub()
            ev.accept()
            return
        if self._resize_edge is not None:
            self._resize_edge = None
            self._resize_geo = None
            self._resize_start = None
            ev.accept()
            return
        self._drag_pos = None
        super().mouseReleaseEvent(ev)

    def mouseDoubleClickEvent(self, ev) -> None:
        """Alt+dbl-click resets the view: right=zoom, middle=pan, left=both."""
        btn = ev.button()
        alt = bool(ev.modifiers() & Qt.KeyboardModifier.AltModifier)
        if alt and not self._gesture_moved:
            if btn == Qt.MouseButton.RightButton:
                self._reset_zoom()
                ev.accept()
                return
            if btn == Qt.MouseButton.MiddleButton:
                self._reset_pan()
                ev.accept()
                return
            if btn == Qt.MouseButton.LeftButton:
                self._reset_view()
                ev.accept()
                return
        ev.ignore()

    def tabletEvent(self, ev):
        t = ev.type()
        pos = ev.position()
        pressure = float(ev.pressure()) if float(ev.pressure()) > 0 else 0.75
        btn = ev.button()
        btns = ev.buttons()
        mid_btn = bool((btn | btns) & Qt.MouseButton.MiddleButton)
        right_btn = bool((btn | btns) & Qt.MouseButton.RightButton)
        alt = bool(ev.modifiers() & Qt.KeyboardModifier.AltModifier)
        # QPointingDevice lives in QtGui (imported at module level) — do NOT
        # re-import it from QtCore here; that ImportError silently disabled
        # stylus-eraser detection.
        eraser_dev = ev.pointerType() == QPointingDevice.PointerType.Eraser
        if t == QEvent.Type.TabletPress:
            if self._stroke is not None:
                ev.accept()
                return
            # Alt + double left-tap (pen nib) resets the view — timed manually
            # since tablet events carry no DblClick type.
            now = time.monotonic()
            quick = (
                alt
                and btn == Qt.MouseButton.LeftButton
                and btn == self._alt_tap_last_btn
                and (now - self._alt_tap_last_t) * 1000.0 <= QApplication.doubleClickInterval()
                and (pos - self._alt_tap_last_pos).manhattanLength() < 8.0
            )
            self._alt_tap_last_btn = btn if alt else None
            self._alt_tap_last_t = now if (alt and btn != Qt.MouseButton.NoButton) else 0.0
            self._alt_tap_last_pos = QPointF(pos)
            if quick:
                self._reset_view()
                ev.accept()
                return
            if alt:
                if right_btn:
                    self._begin_zoom(pos.y(), Qt.MouseButton.RightButton)
                elif mid_btn:
                    self._begin_pan(pos, Qt.MouseButton.MiddleButton)
                ev.accept()
                return
            if mid_btn:
                # barrel-middle scrubs, never draws
                self._begin_scrub(pos.x())
                ev.accept()
                return
            if self._draw_mode and self._dst.contains(pos):
                eraser = eraser_dev or right_btn or self.main_win.canvas.tool == "eraser"
                self._temp_eraser = eraser_dev or right_btn
                self._begin_stroke(pos, pressure, eraser)
                ev.accept()
                return
        if self._zooming and t == QEvent.Type.TabletMove:
            self._move_zoom(pos.y())
            ev.accept()
            return
        if self._panning and t == QEvent.Type.TabletMove:
            self._move_pan(pos)
            ev.accept()
            return
        if (self._zooming or self._panning) and t == QEvent.Type.TabletRelease and btn == self._gesture_btn:
            if self._zooming:
                self._end_zoom()
            else:
                self._end_pan()
            ev.accept()
            return
        if self._scrub_x is not None:
            if t == QEvent.Type.TabletMove:
                self._move_scrub(pos.x())
            elif t == QEvent.Type.TabletRelease and not mid_btn:
                self._end_scrub()
            ev.accept()
            return
        if self._stroke is not None:
            if t == QEvent.Type.TabletMove:
                self._move_stroke(pos, pressure)
                self._present(fast=True)
            elif t == QEvent.Type.TabletRelease:
                self._finish_stroke()
                self._present()
            ev.accept()
            return
        super().tabletEvent(ev)

    def showEvent(self, ev):
        self._timer.start()
        self._video_key = None
        self._ink_key = None
        self._ink = None
        self._active = None
        self._n_rend = 0
        self._update_content_rect()
        self._update_frame()
        # safety: some WM paths restore the main window when focus moves —
        # make sure it stays hidden while PiP is up
        QTimer.singleShot(0, self._keep_main_hidden)
        QTimer.singleShot(150, self._keep_main_hidden)
        super().showEvent(ev)

    def hideEvent(self, ev):
        self._timer.stop()
        self._finish_stroke(cancel=True)
        super().hideEvent(ev)

    def _keep_main_hidden(self) -> None:
        mw = self.main_win
        if mw is not None and hasattr(mw, "btn_pip") and mw.btn_pip.isChecked() and mw.isVisible():
            mw.hide()

    # -- frame source -------------------------------------------------------

    def _current_bgr(self) -> np.ndarray | None:
        mw = self.main_win
        try:
            if getattr(mw, "_is_still", False):
                return getattr(mw, "_still_bgr", None)
            if mw.reader.cap is not None:
                return mw.reader.frame(int(mw.canvas.current_frame))
        except Exception:
            return None
        return None


class CutPill(QFrame):
    """Draggable pill representing one (start, end) cut segment in CutStripWidget."""
    def __init__(self, strip: "CutStripWidget", index: int, start: int, end: int, active: bool = False) -> None:
        super().__init__(strip)
        self.strip = strip
        self.index = index
        self.start = start
        self.end = end
        self.active = active
        self._drag_origin: QPoint | None = None
        self._dragging = False
        self.setObjectName("cutPill")
        self.setProperty("active", bool(active))
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(7, 2, 4, 2)
        lay.setSpacing(5)
        grip = QLabel("⋮⋮")
        grip.setObjectName("cutGrip")
        lay.addWidget(grip)
        txt = QLabel(f"{start + FIRST_FRAME}–{end + FIRST_FRAME} ({end - start + 1}f)")
        lay.addWidget(txt)
        rm = QPushButton()
        rm.setObjectName("cutRemove")
        rm.setIcon(make_tool_icon("x"))
        rm.setIconSize(QSize(10, 10))
        rm.setFixedSize(18, 18)
        rm.setCursor(Qt.CursorShape.PointingHandCursor)
        rm.setToolTip("Remove this cut")
        rm.clicked.connect(lambda _c=False, i=index: self.strip._on_remove(i))
        lay.addWidget(rm)

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = ev.globalPosition().toPoint()
            self._dragging = False
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            ev.accept()
            return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:
        if self._drag_origin is not None and ev.buttons() & Qt.MouseButton.LeftButton:
            pos = ev.globalPosition().toPoint()
            if not self._dragging and (pos - self._drag_origin).manhattanLength() >= 4:
                self._dragging = True
                self.strip._begin_drag(self.index)
            if self._dragging:
                self.strip._update_drag(self.strip.mapFromGlobal(pos))
            ev.accept()
            return
        super().mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            was_dragging = self._dragging
            self._drag_origin = None
            self._dragging = False
            if was_dragging:
                self.strip._end_drag()
            else:
                self.strip._on_select(self.index)
            ev.accept()
            return
        super().mouseReleaseEvent(ev)


class CutStripWidget(QWidget):
    """Horizontal strip of CutPill segments supporting live drag-and-drop reordering."""
    reordered = Signal(int, int)
    removed = Signal(int)
    selected = Signal(int)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._lay = QHBoxLayout(self)
        self._lay.setContentsMargins(4, 2, 4, 2)
        self._lay.setSpacing(4)
        self._lay.addStretch(1)
        self._pills: list[CutPill] = []
        self._drag_idx: int | None = None

    def set_cuts(self, cuts: list[tuple[int, int]], active_idx: int | None = None) -> None:
        while self._lay.count():
            item = self._lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._pills.clear()
        if not cuts:
            hint = QLabel("Full clip active — enter From / To and click + Add Cut (or Use as Timeline)")
            hint.setObjectName("cutHint")
            self._lay.addWidget(hint)
            self._lay.addStretch(1)
            return
        for i, (a, b) in enumerate(cuts):
            pill = CutPill(self, i, a, b, active=(i == self._drag_idx or (self._drag_idx is None and i == active_idx)))
            self._pills.append(pill)
            self._lay.addWidget(pill)
            if i < len(cuts) - 1:
                arr = QLabel("→")
                arr.setObjectName("cutArrow")
                self._lay.addWidget(arr)
        self._lay.addStretch(1)

    def _begin_drag(self, idx: int) -> None:
        self._drag_idx = idx
        for i, p in enumerate(self._pills):
            p.setProperty("active", i == idx)
            p.style().unpolish(p)
            p.style().polish(p)

    def _update_drag(self, local_pos: QPoint) -> None:
        if self._drag_idx is None or not self._pills:
            return
        x = local_pos.x()
        cur = self._drag_idx
        target = cur
        for i, p in enumerate(self._pills):
            mid = p.geometry().center().x()
            if i < cur and x < mid:
                target = i
                break
            if i > cur and x > mid:
                target = i
        if target != cur:
            self._drag_idx = target
            self.reordered.emit(cur, target)

    def _end_drag(self) -> None:
        self._drag_idx = None
        for p in self._pills:
            p.setProperty("active", False)
            p.style().unpolish(p)
            p.style().polish(p)

    def _on_remove(self, idx: int) -> None:
        self.removed.emit(idx)

    def _on_select(self, idx: int) -> None:
        self.selected.emit(idx)


class MainWindow(QMainWindow):
    """
    Main application window containing:
    - Viewport canvas
    - Drawing toolbar (buttons, swatches, sliders for size and opacity)
    - Playback bar (frame navigation, playback buttons, timeline scrubber, timecode)
    - Menu bar, keyboard shortcuts, autosave timers, settings persistence, audio engine
    """
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(title_base())
        self.resize(1280, 820)
        self.project = Project()
        self.reader = VideoReader()
        self._tl_index: int = 0
        self._settings = default_settings()
        self._load_app_settings()
        self.time_mode = "frames"           # 'frames' or 'time'
        self._theme_name = "dark"           # Light mode disabled for now
        self._session_notes: dict = {}      # In-memory per-clip drawings for shot switching
        self._dyn_styles: list = []         # Zero-arg restylers re-run on theme switch
        self.playing = False                # Video playback status
        self.loop = True                    # Loop playback flag
        self.audio_on = True                # Audio enabled flag
        self.audio_volume = 100             # Audio volume (0..100)
        self.export_audio = True            # Include audio in export flag
        self._settings = default_settings()
        self._load_app_settings()
        self._loading_settings = False
        self._player = None
        self._audio_out = None
        # App-wide hover watcher: any widget with a statusTip shows it in the
        # status bar while hovered (see eventFilter). Installed after the UI
        # is built — see end of __init__.
        self._hover_status = False
        self._init_audio_engine()
        self._vol_drag_x = None             # Volume drag state (audio button)
        self._vol_drag_start = 0
        self._vol_dragged = False
        # Maya live sync (scrub Maya <-> scrub InkIt) — per-shot offset support
        self._maya_server = None
        self._migrate_maya_offsets()
        self._maya_offset = int(self._settings.get("maya_offset", 0))
        self._maya_offsets: dict[str, int] = dict(self._settings.get("maya_offsets", {}) or {})
        self._maya_port = int(self._settings.get("maya_port", 6005))
        self._maya_send_port = int(self._settings.get("maya_send_port", 6006))
        self._maya_sync_guard = False
        self._maya_pending_frame = None
        self._maya_sync_timer = QTimer(self)
        self._maya_sync_timer.setInterval(16)
        self._maya_sync_timer.timeout.connect(self._process_maya_pending)
        self._maya_send_fail_until = 0.0

        # Canvas Setup
        self.canvas = Canvas(self.project)
        # Per-tool brush sizes (pen / eraser), applied on tool switch
        self._tool_sizes = {
            "pen": min(max(int(self._settings.get("brush", 6)), 1), 80),
            "eraser": min(max(int(self._settings.get("brush_eraser", 30)), 1), 80),
        }
        # Shot queue: files staged on the left panel for quick switching
        self.queue_paths: list[str] = []
        self._thumbs: dict = {}     # Cached shot-list thumbnails, keyed by path+mtime
        self._is_still = False      # True while a still image (not a video clip) is loaded
        self._still_bgr = None      # Original BGR pixels of the loaded image
        self.queue_index: int = -1
        self.queue_visible = bool(self._settings.get("queue_visible", True))
        self.queue_minimized = bool(self._settings.get("queue_minimized", False))
        self.queue_side = str(self._settings.get("queue_side", "left"))
        if self.queue_side not in ("left", "right"):
            self.queue_side = "left"
        self._prev_minimized = bool(self.queue_minimized)
        # Undo history for redo (per frame: Stroke items or cleared-frame lists)
        self._redo_stack: dict[int, list] = {}
        self._redo_overlay: list = []
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.canvas.strokeFinished.connect(self._on_stroke_finished)
        self.canvas.strokeFinished.connect(self._invalidate_redo)
        self.canvas.strokeFinished.connect(self._on_stroke_finished_autosave)
        self.canvas.toolFromTablet.connect(self._set_tool)
        self.canvas.frameDelta.connect(self._step)
        self.setAcceptDrops(True)
        self._shortcuts = dict(DEFAULT_SHORTCUTS)
        self._load_shortcuts()
        self._actions: dict[str, QAction] = {}

        # Timers
        self.play_timer = QTimer(self)
        self.play_timer.timeout.connect(self._tick)
        self._persist_timer = QTimer(self)
        self._persist_timer.setSingleShot(True)
        self._persist_timer.timeout.connect(self._write_app_settings)
        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.timeout.connect(self._autosave_notes)

        # Build UI & Menus
        self._build_ui()
        self._apply_settings_to_ui()
        self._apply_theme()
        self._build_menus()
        self._build_notes_dock()
        self.statusBar().showMessage(
            "Middle-drag or scroll wheel to change frames."
        )
# Sync indicator — green only when Maya-side maya_inkit_sync.py reports a
        # live connection. Clicking never starts sync from the app (Maya is the
        # only side that syncs); it checks the InkIt shelf button exists in Maya
        # and installs it onto the shelf if it's missing.
        self._maya_status = QLabel()
        self._maya_status.setStyleSheet("padding: 2px 8px; border-radius: 3px; font-weight: 600;")
        self._maya_status.setCursor(Qt.CursorShape.PointingHandCursor)
        self._maya_status.mousePressEvent = lambda e: self._on_maya_status_clicked()
        self.statusBar().addPermanentWidget(self._maya_status)
        self._update_maya_status_indicator()
        geo = self._settings.get("win_geometry") or ""
        if geo:
            self.restoreGeometry(QByteArray.fromBase64(geo.encode("ascii")))
        if bool(self._settings.get("always_on_top", False)):
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        # App-wide hover watcher (status bar tips). Installed last so it never
        # sees events from widgets still under construction.
        QApplication.instance().installEventFilter(self)
        self._cleanup_autosaves()  # purge autosaves older than the configured age
        # Maya sync intentionally starts OFF every launch — no auto-start here.
        # The app only *listens*; sync is initiated from the Maya side when
        # maya_inkit_sync.py runs there. Listening lets the indicator turn
        # green when Maya connects (SYNC 1). Silent: no toolbar message.
        self._start_maya_server(silent=True)

    # -----------------------------------------------------------------------
    # Helper Widget Builders
    # -----------------------------------------------------------------------

    def _vline(self) -> QFrame:
        """Creates a sleek 1px vertical separator line for the toolbar."""
        line = QFrame()
        line.setFrameShape(QFrame.Shape.VLine)
        line.setFrameShadow(QFrame.Shadow.Plain)
        line.setFixedWidth(1)
        line.setFixedHeight(46)
        line.setStyleSheet("QFrame { color: #5a5a64; background: #5a5a64; border: none; }")
        return line

    def _icon_button(self, kind: str, tooltip: str, checkable: bool = False, highlight: bool = False) -> QPushButton:
        """Creates a standard styled 34x34 icon button."""
        btn = QPushButton()
        btn.setFixedSize(34, 34)
        btn.setCheckable(checkable)
        btn.setToolTip(tooltip)
        btn.setIcon(make_tool_icon(kind, True))
        btn.setIconSize(QSize(18, 18))

        def restyle() -> None:
            c = self._colors()
            checked = (
                f"QPushButton:checked {{ background: {c['accent']}; border-color: {c['accent']}; }}"
                "QPushButton:checked:hover { background: #3d5afe; border-color: #3d5afe; }"
                if highlight
                else (
                    f"QPushButton:checked {{ background: {c['card']}; border-color: {c['muted']}; }}"
                    f"QPushButton:checked:hover {{ background: {c['card_hover']}; border-color: {c['muted']}; }}"
                )
            )
            btn.setStyleSheet(
                f"QPushButton {{ background: {c['card']}; border: 1px solid {c['border']};"
                f" border-radius: 4px; padding: 0; }}"
                + checked
                + f"QPushButton:hover {{ background: {c['card_hover']}; }}"
            )

        restyle()
        self._dyn_styles.append(restyle)
        return btn

    def _tool_group(self, *widgets) -> QFrame:
        """Flat modern group: buttons share one strip; thin dividers separate them."""
        box = QFrame()
        box.setObjectName("toolGroup")
        lay = QHBoxLayout(box)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(0)
        seps: list[QWidget] = []
        for i, wdg in enumerate(widgets):
            if i:
                sep = QWidget(box)
                sep.setFixedSize(1, 22)
                seps.append(sep)
                lay.addWidget(sep)
            lay.addWidget(wdg)

        def restyle() -> None:
            c = self._colors()
            box.setStyleSheet(
                "#toolGroup { background: transparent; border: none; }"
                "#toolGroup QPushButton { background: transparent; border: none;"
                " border-radius: 5px; padding: 3px; }"
                f"#toolGroup QPushButton:hover {{ background: {c['card_hover']}; }}"
                f"#toolGroup QPushButton:checked {{ background: {c['accent']}; border: none; }}"
                "#toolGroup QPushButton:checked:hover { background: #3d5afe; }"
            )
            for sep in seps:
                sep.setStyleSheet(f"background:{c['sep']};")

        restyle()
        self._dyn_styles.append(restyle)
        return box

    # -----------------------------------------------------------------------
    # Main UI Construction (_build_ui)
    # -----------------------------------------------------------------------
    def _build_ui(self) -> None:
        """
        Constructs the entire UI hierarchy:
        1. Central Canvas Viewport
        2. Top Toolbar Bar (Tools, Swatches, Sliders)
        3. Bottom Playback Bar (Navigation, Play/Pause, Loop, Audio, Scrubber, Timecode)
        """
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # [QUEUE] Shot queue panel (user-resizable, side configurable) + canvas
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.queue_panel = self._build_queue_panel()
        self.queue_panel.setMinimumWidth(140)
        self.queue_panel.installEventFilter(self)  # right-click side switcher
        self.splitter.addWidget(self.queue_panel)
        self.splitter.addWidget(self.canvas)
        self.splitter.setStretchFactor(1, 1)
        self._apply_queue_side()
        saved_w = int(self._settings.get("queue_width", 220) or 220)
        self.splitter.setSizes(self._splitter_sizes(saved_w))
        self.splitter.splitterMoved.connect(self._queue_split_moved)
        layout.addWidget(self.splitter, 1)
        self._apply_queue_layout()

        # -------------------------------------------------------------------
        # [TOOLBAR] Top Toolbar Bar
        # -------------------------------------------------------------------
        bar = QHBoxLayout()
        bar.setContentsMargins(10, 4, 10, 6)
        bar.setSpacing(8)
        bar.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        wrap = QWidget()
        wrap.setLayout(bar)
        wrap.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._top_wrap = wrap

        def restyle_wrap() -> None:
            c = self._colors()
            wrap.setStyleSheet(
                f"QWidget {{ background: {c['panel']}; color: {c['text']}; }}"
                f"#toolGroup, #toolGroup QWidget {{ background: transparent; }}"
                f"QPushButton {{ background: {c['card']}; border: 1px solid {c['border']};"
                f" padding: 6px 12px; border-radius: 7px; }}"
                f"QPushButton:checked {{ background: {c['accent']}; border-color: #5b82ff; color: white; }}"
                f"QPushButton:hover {{ background: {c['card_hover']}; }}"
                "QPushButton:checked:hover { background: #4c74ff; border-color: #6b8fff; }"
                f"QComboBox, QSpinBox {{ background: {c['card']}; border: 1px solid {c['border']};"
                f" border-radius: 6px; padding: 4px 8px; color: {c['text']}; }}"
                f"QSlider::groove:horizontal {{ height: 5px; background: {c['border']}; border-radius: 3px; }}"
                f"QSlider::handle:horizontal {{ width: 14px; background: {c['text']}; margin: -5px 0; border-radius: 7px; }}"
            )

        restyle_wrap()
        self._dyn_styles.append(restyle_wrap)

        # --- [BUTTON] Pen/Eraser combo (click = toggle, drag = size) ---
        self.btn_tool = ToolButton(value=int(self._settings.get("brush", 6)))
        self.btn_tool.setTool(self._settings.get("tool", "pen") if self._settings.get("tool") in ("pen", "eraser") else "pen")
        self.btn_tool.toolToggled.connect(self._toggle_tool)
        self.btn_tool.sizeDragged.connect(self._on_tool_size)

        # --- [BUTTON] Color Picker Swatch ---
        self.btn_color = QPushButton("  ")
        self.btn_color.setFixedWidth(40)
        self.btn_color.setStyleSheet("background: #ff3b30; border: 1px solid #888; border-radius: 4px;")
        self.btn_color.clicked.connect(self._pick_color)

        # --- [BUTTON] Eyedropper — opens the pen color dialog (shortcut C) ---
        self.btn_picker = self._icon_button("picker", "Pick color from screen — click to assign to pen")
        self.btn_picker.clicked.connect(self._pick_screen_color)

        # --- [BUTTONS] 4 fixed color circles — click applies, double-click assigns ---
        self._pen_swatches = []
        for i in range(4):
            sw = ColorSwatch(i)
            sw.setFixedSize(24, 24)
            sw.setStyleSheet("background:#444; border:2px solid #555; border-radius:12px;")
            sw.assigned.connect(self._assign_swatch_color)
            bar.addWidget(sw)
            self._pen_swatches.append(sw)

        bar.addWidget(self.btn_color)
        bar.addWidget(self.btn_picker)
        bar.addWidget(self.btn_tool)

        # --- [BUTTON] Overlay Layer Toggle — always-visible marks/arcs ---
        # When ON, new strokes are drawn to a layer that persists across all
        # frames instead of the current frame. Toggle off to annotate frames.
        self.btn_overlay = self._icon_button(
            "overlay",
            "Overlay layer — draw marks that stay visible on every frame "
            "(tracking arcs). Toggle off to draw on the current frame instead.",
            checkable=True, highlight=True,
        )
        self.btn_overlay.setChecked(bool(getattr(self.canvas, "overlay_draw", False)))
        self.btn_overlay.toggled.connect(self._toggle_overlay)
        self.btn_overlay.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_overlay.customContextMenuRequested.connect(self._overlay_context_menu)
        bar.addWidget(self.btn_overlay)

        # --- [BOXES] Brush Hardness (top row) + Pen Opacity (middle) + Lazy Mouse (bottom) ---
        self.sl_hard = BoxSlider("Hardness", 0, 100, 100, "%", icon="hardness")
        self.sl_hard.setToolTip("Hardness — click or drag anywhere to adjust")
        self.sl_hard.valueChanged.connect(self._hardness_changed)
        self.sl_pen_op = BoxSlider("Opacity", 0, 100, 100, "%", icon="opacity")
        self.sl_pen_op.setToolTip("Opacity — click or drag anywhere to adjust")
        self.sl_pen_op.valueChanged.connect(self._pen_opacity_changed)
        self.sl_lazy = BoxSlider("Lazy", 0, 100, 0, "%", icon="lazy")
        self.sl_lazy.setToolTip("Lazy mouse — stroke smoothing / stabilization, higher = smoother")
        self.sl_lazy.valueChanged.connect(self._lazy_changed)
        pen_stack = QWidget()
        pen_stack_lay = QVBoxLayout(pen_stack)
        pen_stack_lay.setContentsMargins(0, 0, 0, 0)
        pen_stack_lay.setSpacing(1)
        pen_stack_lay.addWidget(self.sl_hard)
        pen_stack_lay.addWidget(self.sl_pen_op)
        pen_stack_lay.addWidget(self.sl_lazy)
        bar.addWidget(pen_stack)

        bar.addWidget(self._vline())

        # --- [BOXES] Video Clip Opacity (top row) + Notes Opacity (bottom row) ---
        self.sl_clip_op = BoxSlider("Clip", 0, 100, 100, "%", icon="clip")
        self.sl_clip_op.setToolTip("Clip opacity — click or drag anywhere to adjust")
        self.sl_clip_op.valueChanged.connect(self._clip_opacity_changed)
        self.sl_notes_op = BoxSlider("Notes", 0, 100, 100, "%", icon="notes")
        self.sl_notes_op.setToolTip("Notes opacity — click or drag anywhere to adjust")
        self.sl_notes_op.valueChanged.connect(self._notes_opacity_changed)
        media_stack = QWidget()
        media_stack_lay = QVBoxLayout(media_stack)
        media_stack_lay.setContentsMargins(0, 0, 0, 0)
        media_stack_lay.setSpacing(1)
        media_stack_lay.addWidget(self.sl_clip_op)
        media_stack_lay.addWidget(self.sl_notes_op)
        bar.addWidget(media_stack)

        bar.addWidget(self._vline())

        # --- [BUTTON] Show / Hide Notes Toggle (Eye icon) ---
        self.btn_hide = self._icon_button("eye", "Show / hide notes", checkable=True, highlight=True)
        self.btn_hide.setChecked(True)
        self.btn_hide.clicked.connect(self._toggle_notes)
        bar.addWidget(self.btn_hide)

        # --- [BUTTON] Clear Frame Annotations (Trash icon) ---
        self.btn_clear = self._icon_button("trash", "Clear drawings on this frame")
        self.btn_clear.clicked.connect(self._clear_frame)
        bar.addWidget(self.btn_clear)

        bar.addStretch(1)

        # --- [BUTTON] Viewport navigation — zoom / pan / reset in one toggle ---
        # Active: middle-drag pans, right-drag zooms; double-click while active
        # resets (right = zoom, middle = pan, left = both). Alt does the same
        # on any canvas without activating the button.
        self.btn_view = self._icon_button(
            "view_nav",
            "View nav — middle-drag pan, right-drag zoom; double-click: right "
            "resets zoom, middle resets pan, left resets both (or hold Alt)",
            checkable=True, highlight=True,
        )
        self.btn_view.toggled.connect(self._nav_mode_changed)
        self.btn_onion = OnionButton(
            value=min(max(int(self._settings.get("onion_opacity", 35)), 5), 100),
            radius=5,  # matches the pen button's corner rounding
        )
        self.btn_onion.setToolTip("Onion skin — click to toggle, drag to set ghost visibility %")
        self.btn_onion.toggled.connect(self._toggle_onion)
        self.btn_onion.opacityChanged.connect(self._onion_opacity_changed)
        self.spin_onion_prev = ValueBox(initial=1, minimum=0, maximum=5)
        self.spin_onion_prev.setToolTip("Ghost this many drawings BEFORE the current one")
        self.spin_onion_prev.valueChanged.connect(self._onion_depth_changed)
        self.spin_onion_next = ValueBox(initial=1, minimum=0, maximum=5)
        self.spin_onion_next.setToolTip("Ghost this many drawings AFTER the current one")
        self.spin_onion_next.valueChanged.connect(self._onion_depth_changed)

        # [− n +]  onion button (existing painted icon)  [− n +]
        cluster = QWidget()
        clay = QHBoxLayout(cluster)
        clay.setContentsMargins(0, 0, 0, 0)
        clay.setSpacing(6)
        clay.addWidget(self.spin_onion_prev)
        clay.addWidget(self.btn_onion)
        clay.addWidget(self.spin_onion_next)
        bar.addWidget(cluster)
        self.btn_flip_h = self._icon_button(
            "flip_h", "Flip canvas horizontally (Left ↔ Right)", checkable=True, highlight=True,
        )
        self.btn_flip_h.toggled.connect(self._toggle_flip_h)
        self.btn_flip_v = self._icon_button(
            "flip_v", "Flip canvas vertically (Up ↕ Down)", checkable=True, highlight=True,
        )
        self.btn_flip_v.toggled.connect(self._toggle_flip_v)
        bar.addWidget(self._tool_group(self.btn_view, self.btn_flip_h, self.btn_flip_v))
        # --- [BUTTON] PiP — always on top, no controllers ---
        self.btn_pip = QPushButton()
        self.btn_pip.setFixedSize(34, 32)
        self.btn_pip.setIcon(make_tool_icon("pip", True))
        self.btn_pip.setIconSize(QSize(18, 18))
        self.btn_pip.setCheckable(True)
        self.btn_pip.setToolTip("Picture-in-Picture — video only, always on top")
        self.btn_pip.toggled.connect(self._toggle_pip)
        bar.addWidget(self.btn_pip)

        layout.addWidget(wrap)

        # -------------------------------------------------------------------
        # [PLAYBACK BAR] Bottom Playback & Scrubber Controls
        # -------------------------------------------------------------------
        play = QHBoxLayout()
        play.setContentsMargins(10, 0, 10, 10)
        play.setSpacing(8)
        play_wrap = QWidget()
        play_wrap.setLayout(play)
        play_wrap.setStyleSheet(wrap.styleSheet())
        play_wrap.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._play_wrap = play_wrap

        # --- [BUTTON] Previous Drawing (|<) ---
        self.btn_prev_draw = QPushButton()
        self.btn_prev_draw.setFixedSize(46, 34)
        self.btn_prev_draw.setIcon(make_nav_icon("prev", True))
        self.btn_prev_draw.setIconSize(QSize(42, 28))
        self.btn_prev_draw.setToolTip("Previous drawing")

        # --- [BUTTON] Previous Frame (<) ---
        self.btn_prev = QPushButton()
        self.btn_prev.setFixedSize(34, 34)
        self.btn_prev.setIcon(make_nav_icon("prev", False))
        self.btn_prev.setIconSize(QSize(28, 28))
        self.btn_prev.setToolTip("Previous frame")

        # --- [BUTTON] Play / Pause Toggle ---
        self.btn_play = QPushButton()
        self.btn_play.setFixedSize(34, 34)
        self.btn_play.setIconSize(QSize(20, 20))
        self.btn_play.setIcon(self._play_icon(False))

        # --- [BUTTON] Next Frame (>) ---
        self.btn_next = QPushButton()
        self.btn_next.setFixedSize(34, 34)
        self.btn_next.setIcon(make_nav_icon("next", False))
        self.btn_next.setIconSize(QSize(28, 28))
        self.btn_next.setToolTip("Next frame")

        # --- [BUTTON] Next Drawing (>|) ---
        self.btn_next_draw = QPushButton()
        self.btn_next_draw.setFixedSize(46, 34)
        self.btn_next_draw.setIcon(make_nav_icon("next", True))
        self.btn_next_draw.setIconSize(QSize(42, 28))
        self.btn_next_draw.setToolTip("Next drawing")

        # --- [BUTTON] Previous Shot / Clip ---
        self.btn_prev_shot = self._icon_button(
            "shot_prev",
            f"Previous shot (start of clip at first) — Alt+Up ({self._shot_count_str()})",
        )
        self.btn_prev_shot.setFixedSize(34, 34)

        # --- [BUTTON] Next Shot / Clip ---
        self.btn_next_shot = self._icon_button(
            "shot_next",
            f"Next shot (end of clip at last) — Alt+Down ({self._shot_count_str()})",
        )
        self.btn_next_shot.setFixedSize(34, 34)

        # --- [BUTTON] Loop Playback Toggle ---
        self.btn_loop = self._icon_button("loop", "Loop playback", checkable=True, highlight=True)
        self.btn_loop.setChecked(True)
        self.btn_loop.clicked.connect(self._toggle_loop)

        # --- [BUTTON] Audio Playback Toggle (Right-click for audio export menu) ---
        self.btn_audio = VolumeButton()
        self.btn_audio.setFixedSize(34, 34)
        self.btn_audio.setCheckable(True)
        self.btn_audio.setIcon(make_tool_icon("audio", True))
        self.btn_audio.setIconSize(QSize(18, 18))
        self.btn_audio.setChecked(True)
        self.btn_audio.clicked.connect(self._toggle_audio)
        self.btn_audio.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_audio.customContextMenuRequested.connect(self._audio_context_menu)
        self.btn_audio.setToolTip(f"Audio on — drag to set volume ({self.audio_volume}%)")
        self.btn_audio.setVolumeLevel(self.audio_volume)
        self.btn_audio.installEventFilter(self)

        # Connect Navigation Actions
        self.btn_prev.clicked.connect(lambda: self._step(-1))
        self.btn_next.clicked.connect(lambda: self._step(1))
        self.btn_prev_draw.clicked.connect(self.goto_prev_drawing)
        self.btn_next_draw.clicked.connect(self.goto_next_drawing)
        self.btn_prev_shot.clicked.connect(self._queue_prev_shot)
        self.btn_next_shot.clicked.connect(self._queue_next_shot)
        self.btn_play.clicked.connect(self._toggle_play)

        play.addWidget(self.btn_prev_shot)
        play.addWidget(self.btn_prev_draw)
        play.addWidget(self.btn_prev)
        play.addWidget(self.btn_play)
        play.addWidget(self.btn_next)
        play.addWidget(self.btn_next_draw)
        play.addWidget(self.btn_next_shot)
        play.addWidget(self.btn_loop)
        play.addWidget(self.btn_audio)

        # --- [BUTTON] Non-destructive Timeline Trim Toggle ---
        self.btn_trim = self._icon_button(
            "trim",
            "Cut / Trim timeline — connect non-linear frame cuts",
            checkable=True,
            highlight=True,
        )
        self.btn_trim.clicked.connect(self._toggle_trim_bar)
        play.addWidget(self.btn_trim)

        # --- [SLIDER] Timeline Scrubber (TimelineSlider) ---
        self.slider = TimelineSlider(Qt.Orientation.Horizontal)
        self.slider.setEnabled(False)
        self.slider.valueChanged.connect(self._scrub)
        play.addWidget(self.slider, 1)

        # --- [LABEL] Timecode / Frame Number Mode Display ---
        self.lbl_time = ClickableLabel("—")
        self.lbl_time.setMinimumWidth(150)
        self.lbl_time.setToolTip("Click to switch frames / time")
        self.lbl_time.clicked.connect(self._toggle_time_mode)
        play.addWidget(self.lbl_time)

        # --- [LABEL] Video Metadata Display (Dimensions & FPS) ---
        self.lbl_meta = QLabel("")
        self.lbl_meta.setMinimumWidth(140)
        self.lbl_meta.setStyleSheet("color: #bbb;")
        play.addWidget(self.lbl_meta)

        layout.addWidget(self._build_compare_bar())
        layout.addWidget(self._build_trim_bar())
        layout.addWidget(play_wrap)

    def about_text(self) -> str:
        return (
            f"<h3>InkIt {html.escape(display_version())}</h3>"
            f"<p>Version {html.escape(__version__)}"
            + (" — <b>Beta</b>: please report issues and feedback." if "beta" in __version__ else "")
            + "</p><p>Frame-accurate video / image annotation and animation review.</p>"
            "<p><a href='https://github.com/nirrazrima/InkIt'>github.com/nirrazrima/InkIt</a></p>"
        )

    def show_about(self) -> None:
        QMessageBox.about(self, f"About InkIt {display_version()}", self.about_text())

    def _act(self, key: str, slot) -> QAction:
        a = QAction(ACTION_LABELS.get(key, key), self)
        a.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        a.triggered.connect(lambda _checked=False, s=slot: s())
        self._actions[key] = a
        self.addAction(a)
        return a

    def _load_shortcuts(self) -> None:
        path = config_dir() / "shortcuts.json"
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._shortcuts.update({k: str(v) for k, v in data.items() if k in DEFAULT_SHORTCUTS})
            except Exception:
                pass

    def _save_shortcuts(self) -> None:
        path = config_dir() / "shortcuts.json"
        path.write_text(json.dumps(self._shortcuts, indent=2), encoding="utf-8")

    def _apply_shortcuts(self) -> None:
        for key, action in self._actions.items():
            seq = self._shortcuts.get(key, DEFAULT_SHORTCUTS.get(key, ""))
            action.setShortcut(QKeySequence(seq) if seq else QKeySequence())
            action.setShortcutVisibleInContextMenu(True)
            if seq:
                action.setText(f"{ACTION_LABELS.get(key, key)}")
                action.setToolTip(f"{ACTION_LABELS.get(key, key)}  ({seq})")
            tip = ACTION_DESCRIPTIONS.get(key)
            if tip:
                action.setStatusTip(tip)
        # Link toolbar buttons to their actions: the tooltip gains a
        # "[shortcut]" line and hovering shows what it does in the status bar.
        # BUTTON_ACTION_KEYS (top of file) decides which buttons get this.
        for attr, key in BUTTON_ACTION_KEYS.items():
            wdg = getattr(self, attr, None)
            if wdg is None:
                continue
            sc = self._shortcuts.get(key, DEFAULT_SHORTCUTS.get(key, ""))
            base = wdg.toolTip().split("\n[")[0]
            wdg.setToolTip(f"{base}\n[{sc}]" if sc else base)
            desc = ACTION_DESCRIPTIONS.get(key) or ACTION_LABELS.get(key, key)
            wdg.setStatusTip(f"{desc} [{sc}]" if sc else desc)

    def _build_menus(self) -> None:
        m = self.menuBar()
        file_m = m.addMenu("File")
        file_m.addAction(self._act("open_video", self.open_video))
        file_m.addAction(self._act("open_sequence", self.open_sequence))
        file_m.addAction(self._act("open_scene", self.open_scene))
        file_m.addAction(self._act("save_scene", self.save_scene))
        file_m.addSeparator()
        self._recent_open_menu = file_m.addMenu("Recent opened")
        self._recent_saved_menu = file_m.addMenu("Recent saved")
        self._autosave_menu = file_m.addMenu("Autosaves")
        self._rebuild_recent_menus()
        self._rebuild_autosave_menu()
        file_m.addSeparator()
        file_m.addAction(self._act("export", self.export_video))
        file_m.addAction(self._act("export_frames", self.export_annotated_frames))
        file_m.addAction(self._act("export_review", self.export_review_sheet))
        file_m.addSeparator()
        file_m.addAction(self._act("quit", self.close))

        edit = m.addMenu("Edit")
        edit.addAction(self._act("undo", self.undo_stroke))
        edit.addAction(self._act("redo", self.redo_stroke))
        edit.addAction(self._act("clear_frame", self._clear_frame))
        ovl_clear = self._act("clear_overlay", self._clear_overlay)
        edit.addAction(ovl_clear)
        ovl_clear.setEnabled(bool(self.project is not None and self.project.overlay_strokes))
        self._ovl_clear_action = ovl_clear
        edit.addSeparator()
        edit.addAction(self._act("add_note", self.add_text_note))
        edit.addAction(self._act("trim_timeline", self._toggle_trim_bar))
        edit.addSeparator()

        view = m.addMenu("View")
        view.addAction(self._act("toggle_notes", self._hotkey_hide))
        self.act_aot = self._act("always_on_top", lambda: self._toggle_always_on_top(self.act_aot.isChecked()))
        self.act_aot.setCheckable(True)
        self.act_aot.setChecked(bool(self._settings.get("always_on_top", False)))
        view.addAction(self.act_aot)
        self.act_flip_h = self._act("flip_h", lambda: self._toggle_flip_h(self.act_flip_h.isChecked()))
        self.act_flip_h.setCheckable(True)
        view.addAction(self.act_flip_h)
        self.act_flip_v = self._act("flip_v", lambda: self._toggle_flip_v(self.act_flip_v.isChecked()))
        self.act_flip_v.setCheckable(True)
        view.addAction(self.act_flip_v)
        self.act_queue = view.addAction("Shot List")
        self.act_queue.setCheckable(True)
        self.act_queue.setChecked(self.queue_visible)
        self.act_queue.toggled.connect(self._toggle_queue_panel)
        self.act_fov = view.addAction("Frame Counter Overlay")
        self.act_fov.setCheckable(True)
        self.act_fov.setChecked(bool(self._settings.get("frame_overlay", False)))
        self.act_fov.toggled.connect(self._toggle_frame_overlay)
        view.addSeparator()
        self.act_notes_panel = self._act("notes_panel", lambda: self._toggle_notes_dock())
        self.act_notes_panel.setCheckable(True)
        view.addAction(self.act_notes_panel)
        view.addAction(self._act("goto_frame", self._prompt_goto_frame))
        view.addAction(self._act("set_fps", self._prompt_fps))
        view.addSeparator()
        view.addAction(self._act("compare_load", self.load_compare_clip))
        view.addAction(self._act("compare_mode", self._cycle_compare_mode))

        help_m = m.addMenu("Help")
        help_m.addAction("About InkIt…", self.show_about)

        # Antigravity-style sidebar toggles directly on the menu bar:
        # Shots toggle to the left of File, Review Notes toggle on the right.
        def _make_corner_toggle(kind: str, tip: str, checked: bool, slot, pad_left: int, pad_right: int) -> tuple[QWidget, QPushButton]:
            wrap_w = QWidget()
            wl = QHBoxLayout(wrap_w)
            wl.setContentsMargins(pad_left, 2, pad_right, 2)
            wl.setSpacing(0)
            btn = QPushButton()
            btn.setCheckable(True)
            btn.setChecked(checked)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setFixedSize(QSize(26, 24))
            btn.setIconSize(QSize(16, 16))
            btn.setToolTip(tip)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setIcon(make_tool_icon(kind, on=checked))
            btn.clicked.connect(slot)
            wl.addWidget(btn)
            return wrap_w, btn

        left_corner, self.btn_toggle_shots = _make_corner_toggle(
            "sidebar_left", "Toggle Shots Sidebar", self.queue_visible,
            lambda c: self._set_queue_visible(bool(c)), 6, 2,
        )
        right_corner, self.btn_toggle_notes = _make_corner_toggle(
            "sidebar_right", "Toggle Review Notes Sidebar", bool(self._settings.get("notes_panel", False)),
            lambda c: self._toggle_notes_dock(bool(c)), 2, 6,
        )

        def restyle_corners() -> None:
            c = self._colors()
            css = (
                "QWidget { background: transparent; }"
                "QPushButton { background: transparent; border: 1px solid transparent; border-radius: 6px; padding: 0; }"
                f"QPushButton:hover {{ background: {c['card_hover']}; }}"
                f"QPushButton:checked {{ background: {c['card']}; border-color: {c['border']}; }}"
            )
            left_corner.setStyleSheet(css)
            right_corner.setStyleSheet(css)
            self.btn_toggle_shots.setIcon(make_tool_icon("sidebar_left", on=self.btn_toggle_shots.isChecked()))
            self.btn_toggle_notes.setIcon(make_tool_icon("sidebar_right", on=self.btn_toggle_notes.isChecked()))

        restyle_corners()
        self._dyn_styles.append(restyle_corners)
        m.setCornerWidget(left_corner, Qt.Corner.TopLeftCorner)
        m.setCornerWidget(right_corner, Qt.Corner.TopRightCorner)

        self._act("pen", self._toggle_tool)  # B toggles pen <-> eraser
        self._act("overlay", self._shortcut_toggle_overlay)
        self._act("play_pause", self._toggle_play)
        self._act("prev_frame", lambda: self._step(-1))
        self._act("next_frame", lambda: self._step(1))
        self._act("prev_drawing", self.goto_prev_drawing)
        self._act("next_drawing", self.goto_next_drawing)
        self._act("prev_shot", self._queue_prev_shot)
        self._act("next_shot", self._queue_next_shot)
        self._act("brush_smaller", self._brush_smaller)
        self._act("brush_larger", self._brush_larger)
        self._act("pick_color", self._pick_screen_color)
        self._act("pen_color_1", lambda: self._apply_pen_color_slot(0))
        self._act("pen_color_2", lambda: self._apply_pen_color_slot(1))
        self._act("pen_color_3", lambda: self._apply_pen_color_slot(2))
        self._act("pen_color_4", lambda: self._apply_pen_color_slot(3))
        self._act("toggle_loop", self._toggle_loop)
        # -- commands that previously had no shortcut (see SHORTCUTS registry) --
        self._act("time_mode", self._toggle_time_mode)
        self._act("zoom_mode", self._toggle_view_btn)
        self._act("pan_mode", self._toggle_view_btn)
        self._act("reset_view", self.canvas._reset_view)
        self._act("onion", self._hotkey_onion)
        self._act("show_thumbs", self._hotkey_thumbs)
        # register manually-created menu actions so they receive shortcuts too
        self._actions["queue_panel"] = self.act_queue
        self._actions["frame_overlay"] = self.act_fov
        settings_a = self._actions.get("settings")
        if settings_a is not None:
            edit.addAction(settings_a)
        else:
            s_a = QAction("Settings…", self)
            s_a.triggered.connect(self._edit_settings)
            edit.addAction(s_a)
            self._actions["settings"] = s_a
        self._apply_shortcuts()

    def _hotkey_hide(self) -> None:
        self.btn_hide.setChecked(not self.btn_hide.isChecked())
        self._toggle_notes()

    def _toggle_always_on_top(self, on: bool) -> None:
        """Keeps the InkIt window above all other windows."""
        # PiP has its own always-on-top handling — don't fight it
        if getattr(self, "btn_pip", None) and self.btn_pip.isChecked():
            return
        self._settings["always_on_top"] = bool(on)
        self._schedule_save()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, bool(on))
        self.show()

    def _toggle_flip_h(self, on: bool | None = None) -> None:
        """Toggles horizontal (left/right) canvas flip."""
        val = (not self.canvas.flip_h) if on is None else bool(on)
        self.canvas.set_flip(flip_h=val)
        for wdg in (getattr(self, "btn_flip_h", None), getattr(self, "act_flip_h", None)):
            if wdg is not None and wdg.isChecked() != val:
                wdg.blockSignals(True)
                wdg.setChecked(val)
                wdg.blockSignals(False)

    def _toggle_flip_v(self, on: bool | None = None) -> None:
        """Toggles vertical (up/down) canvas flip."""
        val = (not self.canvas.flip_v) if on is None else bool(on)
        self.canvas.set_flip(flip_v=val)
        for wdg in (getattr(self, "btn_flip_v", None), getattr(self, "act_flip_v", None)):
            if wdg is not None and wdg.isChecked() != val:
                wdg.blockSignals(True)
                wdg.setChecked(val)
                wdg.blockSignals(False)

    def resizeEvent(self, ev):
        # Live-resize: keep repainting fast (canvas reuses its last stroke
        # render) and only rebuild the accurate cache once the resize settles.
        try:
            self.canvas._resize_suppress = True
        except Exception:
            pass
        if not hasattr(self, "_resize_timer") or self._resize_timer is None:
            self._resize_timer = QTimer(self)
            self._resize_timer.setSingleShot(True)
            self._resize_timer.timeout.connect(self._resize_settled)
        self._resize_timer.start(150)
        super().resizeEvent(ev)

    def _resize_settled(self) -> None:
        try:
            self.canvas._resize_suppress = False
            self.canvas.update()
        except Exception:
            pass

    def _toggle_pip(self, on: bool) -> None:
        is_pip = bool(on)
        if is_pip:
            if not hasattr(self, "_pip_win") or self._pip_win is None:
                self._pip_win = PipWindow(self)
            self.hide()
            self._pip_win.show()
            self._pip_win.raise_()
            self._pip_win.activateWindow()
        else:
            if hasattr(self, "_pip_win") and self._pip_win is not None:
                self._pip_win._set_draw_mode(False)
                self._pip_win.hide()
            self.show()
            self.raise_()
            self.activateWindow()
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, bool(self._settings.get("always_on_top", False)))
            self.show()

    def _set_tool(self, name: str) -> None:
        self.canvas.tool = name
        if hasattr(self, "btn_tool"):
            self.btn_tool.setTool(name)
            self.btn_tool.setValue(int(self._tool_sizes.get(name, 6)))
        self.canvas.brush = float(self._tool_sizes.get(name, 6))
        self.canvas._apply_brush_cursor()
        if name == "pen":
            self.statusBar().showMessage("Pen — mouse or Wacom (pressure). Flip stylus to erase.")
        else:
            self.statusBar().showMessage("Eraser")
        if not self._loading_settings:
            self._settings["tool"] = name
            self._schedule_save()

    def _toggle_tool(self) -> None:
        self._set_tool("eraser" if self.canvas.tool == "pen" else "pen")

    def _toggle_overlay(self, on: bool) -> None:
        """Switches strokes between the always-visible overlay layer and the
        current frame. Activating passes the current pen color/width."""
        self.canvas.overlay_draw = bool(on)
        self.canvas.update()
        if not self._loading_settings:
            self._settings["overlay_draw"] = on
            self._schedule_save()
        if on:
            self.statusBar().showMessage("Overlay layer ON — marks stay visible on every frame")
        else:
            self.statusBar().showMessage("Drawing on the current frame")

    def _shortcut_toggle_overlay(self) -> None:
        self.btn_overlay.setChecked(not self.btn_overlay.isChecked())

    def _overlay_context_menu(self, pos) -> None:
        """Right-click menu on the overlay button: clear the always-visible
        overlay layer."""
        menu = QMenu(self)
        act = menu.addAction("Toggle overlay layer")
        act.setCheckable(True)
        act.setChecked(bool(self.canvas.overlay_draw))
        act.triggered.connect(self._shortcut_toggle_overlay)
        menu.addSeparator()
        clear_act = menu.addAction("Clear overlay layer")
        clear_act.setEnabled(bool(self.project is not None and self.project.overlay_strokes))
        chosen = menu.exec(self.btn_overlay.mapToGlobal(pos))
        if chosen == clear_act:
            self._clear_overlay()

    def _clear_overlay(self) -> None:
        """Erases every mark on the always-visible overlay layer."""
        if self.project is None:
            return
        if not self.project.overlay_strokes:
            return
        self.project.overlay_strokes.clear()
        self.canvas._overlay_img = None
        self.canvas._overlay_n = 0
        self.canvas._overlay_active = None
        self.canvas._overlay_rendered = 0
        self.canvas.update()
        self.project.user_saved = False
        if hasattr(self, "_ovl_clear_action"):
            self._ovl_clear_action.setEnabled(False)
        self.statusBar().showMessage("Overlay layer cleared")

    def _toggle_view_btn(self) -> None:
        """Z / X shortcuts toggle the combined View nav button."""
        self.btn_view.toggle()

    def _nav_mode_changed(self, on: bool) -> None:
        """Syncs the View nav toolbar toggle with the canvas gesture mode."""
        self.canvas.set_nav_mode(bool(on))

    def _hotkey_onion(self) -> None:
        """Shortcut wrapper around the onion-skin pill button."""
        self.btn_onion.setOn(not self.btn_onion.on)

    def _hotkey_thumbs(self) -> None:
        """Shortcut wrapper around the thumbnails toggle."""
        self.btn_q_thumbs.setChecked(not self.btn_q_thumbs.isChecked())

    def _on_tool_size(self, v: int) -> None:
        """Size changed for the active tool (drag/wheel/keys on the tool button)."""
        self._tool_sizes[self.canvas.tool] = int(v)
        self.canvas.brush = float(v)
        self.canvas._apply_brush_cursor()
        if not self._loading_settings:
            self._settings["brush"] = int(self._tool_sizes["pen"])
            self._settings["brush_eraser"] = int(self._tool_sizes["eraser"])
            self._schedule_save()

    def _apply_color(self, c: QColor) -> None:
        hexcol = c.name(QColor.NameFormat.HexRgb)
        self.canvas.color = c
        self.btn_color.setStyleSheet(f"background: {hexcol}; border: 1px solid #888; border-radius: 4px;")
        self._settings["color"] = hexcol
        if not self._loading_settings:
            self._write_app_settings()
        else:
            self._schedule_save()

    def _pick_color(self) -> None:
        c = QColorDialog.getColor(self.canvas.color, self, "Pen color")
        if c.isValid():
            self._apply_color(c)

    def _pick_screen_color(self) -> None:
        """Eyedropper: hover anywhere on screen for a live preview, click to
        assign the color under the cursor to the pen (Esc / right-click cancels)."""
        try:
            picker = ScreenColorPicker()
        except Exception:
            self._pick_color()  # fallback to the dialog if screen grab fails
            return
        self._screen_picker = picker  # keep a reference while it is open
        picker.picked.connect(self._apply_color)
        picker.destroyed.connect(self._end_screen_pick)
        picker.show()
        picker.activateWindow()
        picker.raise_()

    def _end_screen_pick(self, *_):
        """Picker closed: drop the reference and give focus back to InkIt."""
        self._screen_picker = None
        self.activateWindow()

    def _hardness_changed(self, v: int) -> None:
        self.canvas.hardness = min(max(int(v), 0), 100) / 100.0
        self._settings["hardness"] = int(v)
        self._schedule_save()

    def _lazy_changed(self, v: int) -> None:
        self.canvas.lazy_strength = min(max(int(v), 0), 100) / 100.0
        self._settings["lazy_mouse"] = int(v)
        self._schedule_save()

    def _brush_smaller(self) -> None:
        self.btn_tool.setValue(self.btn_tool.value() - 1)

    def _brush_larger(self) -> None:
        self.btn_tool.setValue(self.btn_tool.value() + 1)

    def _refresh_marks(self) -> None:
        self.slider.set_marks(self.project.annotated_frames())
        self.slider.set_note_marks([(n["start"], n["end"]) for n in getattr(self.project, "text_notes", [])])
        if hasattr(self, "notes_list"):
            self._rebuild_notes_list()

    def goto_prev_drawing(self) -> None:
        frames = self.project.annotated_frames()
        if self.project.is_trimmed():
            a, b = self.project.active_range()
            frames = [f for f in frames if a <= f <= b]
        if not frames:
            return
        cur = self.canvas.current_frame
        prevs = [f for f in frames if f < cur]
        self._show_frame(prevs[-1] if prevs else frames[-1])

    def goto_next_drawing(self) -> None:
        frames = self.project.annotated_frames()
        if self.project.is_trimmed():
            a, b = self.project.active_range()
            frames = [f for f in frames if a <= f <= b]
        if not frames:
            return
        cur = self.canvas.current_frame
        nexts = [f for f in frames if f > cur]
        self._show_frame(nexts[0] if nexts else frames[0])

    def _refresh_color_swatches(self) -> None:
        """4 FIXED color slots — order never changes; double-click assigns a slot."""
        cols = [str(c) for c in (self._settings.get("swatch_colors") or [])][:4]
        while len(cols) < len(SWATCH_COLORS_DEFAULT):
            cols.append(SWATCH_COLORS_DEFAULT[len(cols)])
        self._settings["swatch_colors"] = cols
        for i, sw in enumerate(getattr(self, "_pen_swatches", [])):
            col = cols[i]
            sw.setStyleSheet(
                f"QPushButton {{ background:{col}; border:2px solid #555555;"
                " border-radius:12px; }"
                "QPushButton:hover { border-color:#dddddd; }"
            )
            try:
                sw.clicked.disconnect()
            except Exception:
                pass
            sw.clicked.connect(lambda _=False, cc=col: self._apply_color(QColor(cc)))

    def _apply_pen_color_slot(self, idx: int) -> None:
        """Number-key shortcut: switch the pen to one of the 4 fixed swatch slots."""
        cols = [str(c) for c in (self._settings.get("swatch_colors") or [])][:4]
        while len(cols) < len(SWATCH_COLORS_DEFAULT):
            cols.append(SWATCH_COLORS_DEFAULT[len(cols)])
        if idx < len(cols) and QColor(cols[idx]).isValid():
            self._apply_color(QColor(cols[idx]))
        else:
            self._apply_color(QColor(SWATCH_COLORS_DEFAULT[idx]))

    def _assign_swatch_color(self, idx: int) -> None:
        """Double-click on a fixed slot: pick a color and store it in that slot."""
        cols = [str(c) for c in (self._settings.get("swatch_colors") or [])][:4]
        while len(cols) < len(SWATCH_COLORS_DEFAULT):
            cols.append(SWATCH_COLORS_DEFAULT[len(cols)])
        cur = QColor(cols[idx]) if QColor(cols[idx]).isValid() else QColor(SWATCH_COLORS_DEFAULT[idx])
        col = QColorDialog.getColor(cur, self, f"Assign color to slot {idx + 1}")
        if col.isValid():
            cols[idx] = col.name(QColor.NameFormat.HexRgb)
            self._settings["swatch_colors"] = cols
            self._schedule_save()
            self._refresh_color_swatches()

    def _pen_opacity_changed(self, v: int) -> None:
        self.canvas.pen_opacity = v / 100.0
        self._settings["pen_opacity"] = int(v)
        self._schedule_save()

    def _clip_opacity_changed(self, v: int) -> None:
        self.canvas.clip_opacity = v / 100.0
        self.canvas.update()
        self._settings["clip_opacity"] = int(v)
        self._schedule_save()

    def _notes_opacity_changed(self, v: int) -> None:
        self.canvas.notes_opacity = v / 100.0
        self.canvas.update()
        self._settings["notes_opacity"] = int(v)
        self._schedule_save()

    def _toggle_notes(self) -> None:
        vis = self.btn_hide.isChecked()
        self.canvas.notes_visible = vis
        self.btn_hide.setIcon(make_tool_icon("eye", vis))
        self.btn_hide.setToolTip("Hide notes" if vis else "Show notes")
        self.canvas.update()
        self._settings["notes_visible"] = vis
        self._schedule_save()

    def _clear_frame(self) -> None:
        f = self.canvas.current_frame
        strokes = self.project.strokes.get(f) or []
        if strokes:
            # One entry = whole-frame snapshot (list), distinguishable from undone Strokes
            self._redo_stack[f] = [list(strokes)]
        self.project.strokes[f] = []
        self.canvas.update()
        self._refresh_marks()
        self._autosave_timer.start(250)

    def undo_stroke(self) -> None:
        if self.canvas.overlay_draw and self.project.overlay_strokes:
            self._redo_overlay.append(self.project.overlay_strokes.pop())
            self.canvas._overlay_img = None
            self.canvas._overlay_n = 0
            self.canvas.update()
            self._refresh_marks()
            self._autosave_timer.start(250)
            return
        strokes = self.project.strokes_at(self.canvas.current_frame)
        if strokes:
            self._redo_stack.setdefault(self.canvas.current_frame, []).append(strokes.pop())
            self.canvas.update()
            self._refresh_marks()
            self._autosave_timer.start(250)

    def redo_stroke(self) -> None:
        """Restores the last undone stroke (or whole cleared frame) on this frame,
        or the last undone overlay mark."""
        if self.canvas.overlay_draw and self._redo_overlay:
            self.project.overlay_strokes.append(self._redo_overlay.pop())
            self.canvas._overlay_img = None
            self.canvas._overlay_n = 0
            self.canvas.update()
            self._refresh_marks()
            self._autosave_timer.start(250)
            return
        stack = self._redo_stack.get(self.canvas.current_frame)
        if not stack:
            return
        item = stack.pop()
        if isinstance(item, list):  # A cleared-frame snapshot
            self.project.strokes[self.canvas.current_frame] = list(item)
        else:  # A single undone Stroke
            self.project.strokes_at(self.canvas.current_frame).append(item)
        self.canvas.update()
        self._refresh_marks()
        self._autosave_timer.start(250)

    def _invalidate_redo(self) -> None:
        """New stroke invalidates redo history for that frame (or the overlay)."""
        if self.canvas.overlay_draw:
            self._redo_overlay.clear()
        else:
            self._redo_stack.pop(self.canvas.current_frame, None)

    def _bind_new_project(self, path: str, count: int, fps: float, w: int, h: int, keep_strokes: dict | None = None) -> None:
        # Stash the outgoing media's drawings so switching shots never loses them
        old_path = getattr(self.project, "path", "")
        if not hasattr(self, "_session_text_notes"):
            self._session_text_notes: dict[str, list[dict]] = {}
        if old_path and getattr(self.project, "text_notes", None):
            self._session_text_notes[self._notes_key(old_path)] = list(self.project.text_notes)
        if old_path and not (bool(getattr(self.canvas, "is_board", False)) and not old_path):
            if any(s.points for lst in self.project.strokes.values() for s in lst):
                self._session_notes[self._notes_key(old_path)] = dict(self.project.strokes)
        self.project = Project()
        self._redo_stack = {}
        self._redo_overlay = []
        self.project.path = path
        self.project.fps = fps
        self.project.frame_count = max(count, 1)
        self.project.width = w
        self.project.height = h
        if keep_strokes is not None:
            self.project.strokes = keep_strokes
        self.project.text_notes = list(self._session_text_notes.pop(self._notes_key(path), [])) if path else []
        self.canvas.project = self.project
        still = bool(self._is_still)
        board = bool(getattr(self.canvas, "is_board", False))
        self.slider.blockSignals(True)
        self.slider.setEnabled((not still) or board)
        self.slider.setRange(0, max(self.project.frame_count - 1, 0))
        self.slider.setValue(0)
        self.slider.blockSignals(False)
        board = board or bool(getattr(self.canvas, "is_board", False))
        self.btn_play.setEnabled(
            (not still and not board) or (board and self.project.frame_count > 1)
        )
        self.playing = False
        self.play_timer.stop()
        self.btn_play.setIcon(self._play_icon(False))
        if still or board:
            if getattr(self, "_player", None) is not None:
                try:
                    self._player.stop()
                except Exception:
                    pass
        elif is_sequence_path(path):
            if getattr(self, "_player", None) is not None:
                try:
                    self._player.stop()
                    self._player.setSource(QUrl())
                except Exception:
                    pass
        else:
            self._load_clip_audio(path)
        self.project.native_fps = float(fps)
        self.project.fps_override = None
        saved_fps = (self._settings.get("fps_overrides", {}) or {}).get(self._notes_key(path)) if path else None
        if saved_fps:
            self._apply_fps(float(saved_fps), remember=False)
        self._show_frame(0)
        self._sync_trim_bar_bounds()
        self._refresh_marks()
        self._update_meta_label()
        self.setWindowTitle(f"{title_base()} — {Path(path).name}")
        self._load_maya_offset_for_path(path)

    def _update_meta_label(self) -> None:
        w, h = int(self.project.width or 0), int(self.project.height or 0)
        if self._is_still:
            self.lbl_meta.setText(f"{w}×{h}   image")
            return
        fps_txt = f"{float(self.project.fps or 24.0):.3f}".rstrip("0").rstrip(".")
        kind = "   seq" if is_sequence_path(self.project.path) else ""
        star = "*" if self.project.fps_override else ""
        self.lbl_meta.setText(f"{w}×{h}   {fps_txt}{star} fps{kind}")

    def _apply_fps(self, fps: float | None, remember: bool = True) -> None:
        """Sets (or clears with None) the frame-rate override for the current clip."""
        native = float(getattr(self.project, "native_fps", self.project.fps) or 24.0)
        if fps is not None and abs(float(fps) - native) < 1e-6 and not is_sequence_path(self.project.path):
            fps = None
        self.project.fps_override = float(fps) if fps else None
        self.project.fps = float(fps) if fps else native
        path = getattr(self.project, "path", "") or ""
        if remember and path:
            fo = dict(self._settings.get("fps_overrides", {}) or {})
            if fps:
                fo[self._notes_key(path)] = float(fps)
            else:
                fo.pop(self._notes_key(path), None)
            self._settings["fps_overrides"] = fo
            self._schedule_save()
            self._autosave_timer.start(250)
        # Audio is timed by the media's own rate: retimed playback runs silent
        if path and not is_sequence_path(path) and not self._is_still and getattr(self, "_player", None) is not None:
            try:
                if self.project.fps_override:
                    self._player.stop()
                    self._player.setSource(QUrl())
                elif self._player.source().isEmpty():
                    self._load_clip_audio(path)
            except Exception:
                pass
        if self.playing:
            self.play_timer.start(max(8, int(1000 / max(self.project.fps, 1))))
        self._update_meta_label()
        self._update_time_label()

    def _prompt_fps(self) -> None:
        if not self._clip_open() or self._is_still:
            return
        native = float(getattr(self.project, "native_fps", self.project.fps) or 24.0)
        nat_txt = f"{native:.3f}".rstrip("0").rstrip(".")
        items = [f"Native ({nat_txt})", "12", "23.976", "24", "25", "29.97", "30", "48", "50", "60", "Custom…"]
        cur = f"{float(self.project.fps):.3f}".rstrip("0").rstrip(".") if self.project.fps_override else items[0]
        idx = items.index(cur) if cur in items else 0
        choice, ok = QInputDialog.getItem(self, "Frame rate", "Playback / export frame rate:", items, idx, False)
        if not ok:
            return
        if choice.startswith("Native"):
            self._apply_fps(None)
        elif choice.startswith("Custom"):
            val, ok = QInputDialog.getDouble(self, "Frame rate", "Frames per second:", float(self.project.fps), 1.0, 240.0, 3)
            if ok:
                self._apply_fps(float(val))
        else:
            self._apply_fps(float(choice))
        self.statusBar().showMessage(f"Frame rate: {self.project.fps:g} fps" + ("  (override — audio muted)" if self.project.fps_override and not is_sequence_path(self.project.path) else ""), 4000)

    def open_sequence(self) -> None:
        """Pick any frame of a numbered PNG/JPG/EXR/TIFF sequence."""
        path, _ = QFileDialog.getOpenFileName(
            self, "Open image sequence (pick any frame)", self._open_start_dir(),
            "Image sequences (*.png *.jpg *.jpeg *.exr *.tif *.tiff *.bmp);;All files (*.*)"
        )
        if not path:
            return
        pat = sequence_pattern_for(path)
        if not pat:
            QMessageBox.information(self, "Image sequence", "No numbered sibling frames found — opening as a still image.")
            self._set_queue([path])
            return
        self._set_queue([pat])

    def _notes_key(self, p: str) -> str:
        try:
            return str(Path(p).resolve()).lower()
        except Exception:
            return str(p).lower()

    def _open_start_dir(self) -> str:
        d = self._settings.get("last_open_dir") or ""
        return d if d and Path(d).is_dir() else ""

    def _save_start_dir(self) -> str:
        d = self._settings.get("last_save_dir") or ""
        if d and Path(d).is_dir() and not self._is_autosave_dir(d):
            return d
        return ""

    def get_autosave_dir(self) -> Path:
        custom = (self._settings.get("autosave_dir") or "").strip()
        if custom:
            p = Path(custom)
            p.mkdir(parents=True, exist_ok=True)
            return p
        return default_autosave_dir()

    def _is_autosave_dir(self, path: str | Path) -> bool:
        try:
            return Path(path).resolve() == self.get_autosave_dir().resolve()
        except Exception:
            return False

    def _edit_settings(self) -> None:
        cur = {
            "mode": self.canvas.cursor_mode,
            "custom": self.canvas.cursor_custom,
            "color": self.canvas.cursor_color.name(QColor.NameFormat.HexRgb),
            "width": self.canvas.cursor_width,
            "dot": self.canvas.cursor_dot,
            "antialias": bool(self.canvas.antialias),
            "pressure_curve": [list(q) for q in getattr(self.canvas, "pressure_curve", DEFAULT_PRESSURE_CURVE)],
            "onion_prev": self.canvas.onion_prev.name(QColor.NameFormat.HexRgb),
            "onion_next": self.canvas.onion_next.name(QColor.NameFormat.HexRgb),
        }
        dlg = SettingsDialog(
            self.get_autosave_dir(), default_autosave_dir(), cur, dict(self._shortcuts), self,
            autodelete=bool(self._settings.get("autosave_autodelete", True)),
            max_days=int(self._settings.get("autosave_max_days", 90)),
            onion_opacity=int(self._settings.get("onion_opacity", 35)),
            open_behavior=str(self._settings.get("open_behavior", "replace")),
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            if dlg.deleted:
                self._rebuild_autosave_menu()
            return
        sm = dlg.shortcuts_result()
        if sm != self._shortcuts:
            self._shortcuts = sm
            self._save_shortcuts()
            self._apply_shortcuts()
        chosen = dlg.chosen_dir()
        default = str(default_autosave_dir())
        self._settings["autosave_dir"] = "" if chosen.replace("\\", "/").lower() == default.replace("\\", "/").lower() else chosen
        ad_on, ad_days = dlg.autodelete_settings()
        self._settings["autosave_autodelete"] = ad_on
        self._settings["autosave_max_days"] = ad_days
        self._settings["open_behavior"] = dlg.open_behavior_result()
        cs = dlg.cursor_settings()
        aa = dlg.antialias_enabled()
        curve = dlg.pressure_curve()
        oprev, onext = dlg.onion_colors()
        self.canvas.set_cursor_config(cs["mode"], cs["custom"], QColor(cs["color"]), cs["width"], cs["dot"])
        self.canvas.antialias = aa
        self.canvas.pressure_curve = curve
        self.canvas.onion_prev = QColor(oprev)
        self.canvas.onion_next = QColor(onext)
        self.btn_onion.setValue(dlg.onion_visibility())  # syncs canvas + settings
        self._schedule_save()
        self.canvas.update()
        self._settings.update({
            "cursor_mode": cs["mode"],
            "cursor_custom": cs["custom"],
            "cursor_color": cs["color"],
            "cursor_width": cs["width"],
            "cursor_dot": cs["dot"],
            "pen_antialias": aa,
            "pen_pressure_curve": curve,
            "onion_prev": oprev,
            "onion_next": onext,
        })
        self._write_app_settings()
        self._rebuild_autosave_menu()
        self._cleanup_autosaves()
        if dlg.deleted:
            self.statusBar().showMessage("Autosave notes deleted", 3000)

    def _cleanup_autosaves(self) -> None:
        """Settings ▸ Autosave: delete autosave files older than the configured age."""
        if not bool(self._settings.get("autosave_autodelete", True)):
            return
        try:
            max_days = max(1, min(365, int(self._settings.get("autosave_max_days", 90))))
            cutoff = time.time() - max_days * 86400.0
            removed = 0
            for f in self.get_autosave_dir().glob("*.inkit"):
                try:
                    if f.is_file() and f.stat().st_mtime < cutoff:
                        f.unlink()
                        removed += 1
                except OSError:
                    continue
            if removed and hasattr(self, "_autosave_menu"):
                self._rebuild_autosave_menu()
        except (OSError, ValueError, TypeError):
            return

    def open_autosave(self) -> None:
        folder = str(self.get_autosave_dir())
        path, _ = QFileDialog.getOpenFileName(
            self, "Open autosave", folder, "InkIt autosave (*_autosave.inkit);;InkIt (*.inkit);;JSON (*.json)"
        )
        if path:
            self._open_scene_path(path)

    def _rebuild_autosave_menu(self) -> None:
        if not hasattr(self, "_autosave_menu"):
            return
        self._autosave_menu.clear()
        open_folder = QAction("Open autosave folder…", self)
        open_folder.triggered.connect(self.open_autosave)
        self._autosave_menu.addAction(open_folder)
        self._autosave_menu.addSeparator()
        folder = self.get_autosave_dir()
        files = sorted(
            list(folder.glob("*_autosave.inkit")) + list(folder.glob("*_autosave*.json")),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not files:
            empty = QAction("(empty)", self)
            empty.setEnabled(False)
            self._autosave_menu.addAction(empty)
            return
        for f in files[:20]:
            act = QAction(f.name, self)
            act.setToolTip(str(f))
            act.triggered.connect(lambda _=False, p=str(f): self._open_scene_path(p))
            self._autosave_menu.addAction(act)

    # -----------------------------------------------------------------------
    # Shot Queue (left panel)
    # -----------------------------------------------------------------------

    def _build_queue_panel(self) -> QWidget:
        """Left-side dock panel listing staged clips/scenes for quick switching."""
        panel = QWidget()
        panel.setMinimumWidth(140)

        v = QVBoxLayout(panel)
        v.setContentsMargins(6, 8, 6, 8)
        v.setSpacing(6)
        self._q_vlayout = v

        title_row = QHBoxLayout()
        title_row.setContentsMargins(2, 0, 2, 0)
        title_row.setSpacing(6)
        self._lbl_q_title = QLabel("Shots")
        title_row.addWidget(self._lbl_q_title)
        self.lbl_queue_count = QLabel("")
        title_row.addWidget(self.lbl_queue_count)
        title_row.addStretch(1)
        v.addLayout(title_row)

        head = QHBoxLayout()
        head.setSpacing(4)
        head.setContentsMargins(0, 0, 0, 0)

        self.btn_q_add = self._queue_button("plus", "Add shots…")
        self.btn_q_add.clicked.connect(self._queue_add_dialog)
        head.addWidget(self.btn_q_add)
        self.btn_q_open = self._queue_button("open", "Open shot list…")
        self.btn_q_open.clicked.connect(self._queue_open_list)
        head.addWidget(self.btn_q_open)
        self.btn_q_save = self._queue_button("save", "Save shot list…")
        self.btn_q_save.clicked.connect(self._queue_save_list)
        head.addWidget(self.btn_q_save)
        self.btn_q_del = self._queue_button("trash", "Delete selected")
        self.btn_q_del.clicked.connect(self._queue_delete_selected)
        head.addWidget(self.btn_q_del)
        self.btn_q_clear = self._queue_button("x", "Empty the shot list")
        self.btn_q_clear.clicked.connect(self._queue_clear)
        head.addWidget(self.btn_q_clear)
        self.btn_q_thumbs = self._queue_button("grid", "Show / hide thumbnails")
        self.btn_q_thumbs.setCheckable(True)
        self.btn_q_thumbs.setChecked(bool(self._settings.get("queue_thumbs", True)))
        self.btn_q_thumbs.toggled.connect(self._toggle_queue_thumbs)
        head.addWidget(self.btn_q_thumbs)
        head.addStretch(1)

        self._q_head = QWidget()
        self._q_head.setLayout(head)
        v.addWidget(self._q_head, 0, Qt.AlignmentFlag.AlignTop)

        self.queue_list = QueueList()
        self.queue_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.queue_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.queue_list.deleteRequested.connect(self._queue_delete_selected)
        self.queue_list.rowsMoved.connect(self._queue_reordered)
        self.queue_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.queue_list.customContextMenuRequested.connect(self._show_queue_menu)
        self.queue_list.itemClicked.connect(self._on_queue_clicked)
        self.queue_list.itemDoubleClicked.connect(self._on_queue_clicked)

        def restyle_panel() -> None:
            c = self._colors()
            panel.setStyleSheet(f"QWidget {{ background: {c['panel']}; }}")
            self._lbl_q_title.setStyleSheet(
                f"color: {c['subtext']}; font-weight: 600; font-size: 12px; background: transparent;"
            )
            self.lbl_queue_count.setStyleSheet(
                f"color:{c['muted']}; background:transparent; font-size: 11px;"
            )
            self.queue_list.setStyleSheet(
                f"QListWidget {{ background: {c['list_bg']}; border: 1px solid {c['border']};"
                f" border-radius: 8px; color: {c['text']}; outline: none; font-size: 12px; padding: 4px; }}"
                f"QListWidget::item {{ padding: 6px 8px; border-radius: 6px; margin-bottom: 2px; }}"
                f"QListWidget::item:selected {{ background: {c['accent']}; color: white; }}"
                f"QListWidget::item:hover:!selected {{ background: {c['card_hover']}; }}"
            )

        restyle_panel()
        self._dyn_styles.append(restyle_panel)
        v.addWidget(self.queue_list, 1)
        return panel

    def _queue_button(self, kind: str, tooltip: str) -> QPushButton:
        btn = QPushButton()
        btn.setFixedSize(26, 26)
        if kind in ("prev", "next"):
            btn.setIcon(make_nav_icon(kind, False))
            btn.setIconSize(QSize(22, 14))
        else:
            btn.setIcon(make_tool_icon(kind, True))
            btn.setIconSize(QSize(14, 14))
        btn.setToolTip(tooltip)

        def restyle() -> None:
            c = self._colors()
            btn.setStyleSheet(
                f"QPushButton {{ background: {c['card']}; border: 1px solid {c['border']};"
                f" border-radius: 4px; padding: 0; }}"
                f"QPushButton:hover {{ background: {c['card_hover']}; }}"
                f"QPushButton:checked {{ background: {c['accent']}; border-color: {c['accent']}; }}"
                f"QPushButton:disabled {{ background: transparent; border-color: {c['border']}; }}"
            )

        restyle()
        self._dyn_styles.append(restyle)
        return btn

    def _set_queue(self, paths: list[str]) -> None:
        """Adds `paths` to the shot list (deduped); opens the first new one if nothing is open."""
        fresh = [p for p in paths if Path(p).suffix.lower() in (".mp4", ".mov", ".inkit", ".json") or _is_image_path(p) or is_sequence_path(p)]
        if not fresh:
            return
        if self.queue_paths:
            known = {str(Path(p).resolve()).lower() for p in self.queue_paths}
            new = [p for p in fresh if str(Path(p).resolve()).lower() not in known]
            self.queue_paths.extend(new)
            self._queue_refresh()
            if self.queue_index < 0 and new:
                self._queue_open(self.queue_paths.index(new[0]))
            elif new:
                self.statusBar().showMessage(f"Added {len(new)} shot(s) to the list")
            else:
                self.statusBar().showMessage("Already in the list")
            return
        self.queue_paths = fresh
        self.queue_index = -1
        self._queue_refresh()
        self._queue_open(0)

    def _append_to_queue(self, paths: list[str]) -> None:
        """Adds files to the shot list (deduped); selects & opens the first if none is active."""
        fresh = [p for p in paths if Path(p).suffix.lower() in (".mp4", ".mov", ".inkit", ".json") or _is_image_path(p) or is_sequence_path(p)]
        if not fresh:
            return
        known = {str(Path(p).resolve()).lower() for p in self.queue_paths}
        new = [p for p in fresh if str(Path(p).resolve()).lower() not in known]
        self.queue_paths.extend(new)
        self._queue_refresh()
        if self.queue_index < 0 and new:
            self._queue_open(self.queue_paths.index(new[0]))
        elif new:
            self.statusBar().showMessage(f"Added {len(new)} shot(s) to the list")
        else:
            self.statusBar().showMessage("Already in the list")

    def _replace_queue(self, paths: list[str]) -> None:
        """Swaps the whole list (used by Open list) and opens the first entry."""
        fresh = [p for p in paths if Path(p).suffix.lower() in (".mp4", ".mov", ".inkit", ".json") or _is_image_path(p) or is_sequence_path(p)]
        self.queue_paths = fresh
        self.queue_index = -1
        self._queue_refresh()
        if fresh:
            self._queue_open(0)

    def _queue_refresh(self) -> None:
        thumbs = bool(self._settings.get("queue_thumbs", True))
        self.queue_list.blockSignals(True)
        self.queue_list.clear()
        self.queue_list.setIconSize(QSize(72, 40) if thumbs else QSize(1, 1))
        for i, p in enumerate(self.queue_paths):
            item = QListWidgetItem(f"{i + 1}.  {Path(p).name}")
            if thumbs:
                item.setIcon(self._make_thumb(p))
                item.setSizeHint(QSize(0, 48))
            else:
                item.setSizeHint(QSize(0, 26))
            item.setToolTip(p)
            item.setData(Qt.ItemDataRole.UserRole, p)
            self.queue_list.addItem(item)
        self.queue_list.blockSignals(False)
        if 0 <= self.queue_index < len(self.queue_paths):
            self.queue_list.setCurrentRow(self.queue_index)
        self.lbl_queue_count.setText(f"{len(self.queue_paths)}")

    def _queue_reordered(self) -> None:
        """Syncs queue_paths after a drag & drop move; the open shot stays open."""
        order = [
            str(self.queue_list.item(i).data(Qt.ItemDataRole.UserRole))
            for i in range(self.queue_list.count())
        ]
        if not order or len(order) != len(set(order)):
            self._queue_refresh()  # pathological drop state — rebuild canonical list
            return
        cur = (
            self.queue_paths[self.queue_index]
            if 0 <= self.queue_index < len(self.queue_paths)
            else None
        )
        self.queue_paths = order
        if cur is not None and cur in self.queue_paths:
            self.queue_index = self.queue_paths.index(cur)
        for i in range(self.queue_list.count()):
            it = self.queue_list.item(i)
            it.setText(f"{i + 1}.  {Path(str(it.data(Qt.ItemDataRole.UserRole))).name}")
        if 0 <= self.queue_index < len(self.queue_paths):
            self.queue_list.setCurrentRow(self.queue_index)
        self.statusBar().showMessage("Shot list reordered")

    def _toggle_queue_thumbs(self, on: bool) -> None:
        self._settings["queue_thumbs"] = bool(on)
        self._schedule_save()
        self._queue_refresh()

    def _queue_split_moved(self, pos: int, _index: int) -> None:
        if self.queue_side == "right":
            self._settings["queue_width"] = int(max(0, self.splitter.width() - pos))
        else:
            self._settings["queue_width"] = int(pos)
        self._schedule_save()

    def _make_thumb(self, path: str) -> QIcon:
        """Small preview icon for a shot-list entry: video frame grab, image, or placeholder."""
        try:
            key = f"{path}|{int(Path(path).stat().st_mtime)}"
        except OSError:
            key = path
        if key in self._thumbs:
            return self._thumbs[key]
        pm = QPixmap()
        ext = Path(path).suffix.lower()
        try:
            if is_sequence_path(path):
                files, _first = sequence_files(path)
                fr = read_image_bgr(files[len(files) // 10]) if files else None
                if fr is not None:
                    pm = QPixmap.fromImage(bgr_to_qimage(fr))
            elif ext in (".mp4", ".mov") and cv2 is not None:
                cap = cv2.VideoCapture(path)
                n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, int(n * 0.1)))
                ok, fr = cap.read()
                cap.release()
                if ok and fr is not None:
                    h, w = fr.shape[:2]
                    rgb = cv2.cvtColor(fr, cv2.COLOR_BGR2RGB)
                    pm = QPixmap.fromImage(
                        QImage(rgb.data, w, h, w * 3, QImage.Format.Format_RGB888).copy()
                    )
            elif _is_image_path(path):
                pm = QPixmap(path)
        except Exception:
            pm = QPixmap()
        if pm.isNull():
            # Placeholder tile for scenes (.inkit/.json) and unreadable files
            pm = QPixmap(96, 54)
            pm.fill(QColor("#232329"))
            pp = QPainter(pm)
            pp.setPen(QColor("#8a8a95"))
            fo = pp.font()
            fo.setBold(True)
            fo.setPointSize(16)
            pp.setFont(fo)
            pp.drawText(pm.rect(), int(Qt.AlignmentFlag.AlignCenter), "S")
            pp.end()
        pm = pm.scaled(
            96, 54,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        ic = QIcon(pm)
        self._thumbs[key] = ic
        return ic

    def _queue_open(self, index: int) -> None:
        """Opens queue entry `index`; selection only moves on success."""
        if not (0 <= index < len(self.queue_paths)):
            return
        path = self.queue_paths[index]
        ext = Path(path).suffix.lower()
        if ext in (".mp4", ".mov") or is_sequence_path(path):
            ok = self._open_video_path(path)
        elif _is_image_path(path):
            ok = self._open_image_path(path)
        else:
            self._open_scene_path(path)
            ok = self.project.path is not None
        if not ok:
            return
        self.queue_index = index
        self.queue_list.setCurrentRow(index)
        self.statusBar().showMessage(
            f"Shot {index + 1} / {len(self.queue_paths)}: {Path(path).name}"
        )

    def _clip_open(self) -> bool:
        """True when a video, still image, or drawing board is in the viewport."""
        if getattr(self.canvas, "is_board", False):
            return True
        if getattr(self, "_is_still", False) and getattr(self, "_still_bgr", None) is not None:
            return True
        return self.reader.cap is not None

    def _queue_next_shot(self) -> None:
        """Moves to the next shot in the shot list; with no next shot
        (end of list or empty list), pauses at the end of the current clip."""
        if self.queue_paths and self.queue_index + 1 < len(self.queue_paths):
            self._queue_open(self.queue_index + 1)
            return
        if not self._clip_open():
            self.statusBar().showMessage("No shots in the shot list")
            return
        if self.playing:
            self._toggle_play()  # pause so the end frame stays on screen
        self._show_frame(max(self.project.frame_count - 1, 0))
        self.statusBar().showMessage("No next shot — end of clip")

    def _queue_prev_shot(self) -> None:
        """Moves to the previous shot in the shot list; with no previous shot
        (start of list or empty list), pauses at the start of the current clip."""
        if self.queue_paths and self.queue_index - 1 >= 0:
            self._queue_open(self.queue_index - 1)
            return
        if not self._clip_open():
            self.statusBar().showMessage("No shots in the shot list")
            return
        if self.playing:
            self._toggle_play()  # pause so the first frame stays on screen
        self._show_frame(0)
        self.statusBar().showMessage("No previous shot — start of clip")

    def _shot_count_str(self) -> str:
        if not self.queue_paths:
            return "no shots in the list"
        return f"{self.queue_index + 1} / {len(self.queue_paths)} shots"


    def _close_clip(self) -> None:
        """Releases any open clip/board/still and restores the empty
        'Drag your videos/images here' drop state."""
        # Stash the outgoing clip's drawings so re-dropping it restores them,
        # exactly like a normal shot switch.
        old_path = getattr(self.project, "path", "")
        if old_path and any(s.points for lst in self.project.strokes.values() for s in lst):
            self._session_notes[self._notes_key(old_path)] = dict(self.project.strokes)
        self.playing = False
        self.play_timer.stop()
        if getattr(self, "_player", None) is not None:
            try:
                self._player.stop()
                self._player.setSource(QUrl())
            except Exception:
                pass
        self.reader.close()
        self.project = Project()
        self._redo_stack = {}
        self._redo_overlay = []
        self.canvas.project = self.project
        self.canvas.is_board = False
        self.canvas.set_frame_image(None)
        self.canvas.current_frame = 0
        self.canvas.update()
        self._is_still = False
        self._still_bgr = None
        self._redo_stack = {}
        self._redo_overlay = []
        self.slider.blockSignals(True)
        self.slider.setEnabled(False)
        self.slider.setRange(0, 0)
        self.slider.setValue(0)
        self.slider.blockSignals(False)
        self.btn_play.setEnabled(False)
        self.btn_play.setIcon(self._play_icon(False))
        self._update_time_label()
        self._refresh_marks()
        if getattr(self, "compare_path", None):
            self.close_compare()

    def _queue_clear(self) -> None:
        self.queue_paths = []
        self.queue_index = -1
        self._queue_refresh()
        # An empty shot list must mean an empty viewport: stop playback and
        # release the open clip so the placeholder shows again.
        self._close_clip()

    def _queue_delete_selected(self) -> None:
        """Removes selected entries; if the open shot was removed, selects the next one."""
        rows = sorted({self.queue_list.row(i) for i in self.queue_list.selectedItems()})
        if not rows:
            return
        cur = self.queue_index
        for r in reversed(rows):
            del self.queue_paths[r]
        if cur in rows:
            nxt = min(rows[0], len(self.queue_paths) - 1)
            self._queue_refresh()
            if 0 <= nxt < len(self.queue_paths):
                self._queue_open(nxt)
            else:
                self._close_clip()
                self.statusBar().showMessage(f"Removed {len(rows)} shot(s) from the list")
            return
        self.queue_index = cur - sum(1 for r in rows if r < cur)
        self._queue_refresh()
        self.statusBar().showMessage(f"Removed {len(rows)} shot(s) from the list")

    def _build_queue_menu(self) -> QMenu:
        m = QMenu(self)
        m.addAction("Add…", self._queue_add_dialog)
        act_del = m.addAction("Delete selected", self._queue_delete_selected)
        act_del.setEnabled(bool(self.queue_list.selectedItems()))
        m.addAction("Clear list", self._queue_clear)
        m.addSeparator()
        m.addAction("Open list…", self._queue_open_list)
        m.addAction("Save list…", self._queue_save_list)
        return m

    def _show_queue_menu(self, pos) -> None:
        self._build_queue_menu().exec(self.queue_list.mapToGlobal(pos))

    def _queue_add_dialog(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Add shot(s)", self._open_start_dir(),
            "Shots (*.mp4 *.mov *.MP4 *.MOV *.inkit *.json *.png *.jpg *.jpeg *.bmp *.webp);;All files (*.*)",
        )
        if paths:
            self._append_to_queue(paths)

    def _save_list_file(self, path: str) -> None:
        Path(path).write_text("\n".join(self.queue_paths), encoding="utf-8")
        self._settings["last_list_dir"] = str(Path(path).parent)
        self.statusBar().showMessage(f"Shot list saved: {path}")

    def _load_list_file(self, path: str) -> None:
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except Exception as e:
            QMessageBox.critical(self, "Open shot list", str(e))
            return
        paths = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]
        valid = [p for p in paths if Path(p).is_file()]
        if not valid:
            QMessageBox.warning(self, "Open shot list", "No existing files found in this list.")
            return
        self._settings["last_list_dir"] = str(Path(path).parent)
        missing = len(paths) - len(valid)
        self._replace_queue(valid)
        if missing:
            self.statusBar().showMessage(f"Loaded {len(valid)} shots ({missing} missing skipped)")

    def _queue_save_list(self) -> None:
        if not self.queue_paths:
            QMessageBox.information(self, "Save shot list", "The list is empty.")
            return
        start = self._settings.get("last_list_dir") or self._open_start_dir() or ""
        path, _ = QFileDialog.getSaveFileName(
            self, "Save shot list", str(Path(start) / "shots.txt"),
            "Shot list (*.txt);;All files (*.*)",
        )
        if path:
            self._save_list_file(path)

    def _queue_open_list(self) -> None:
        start = self._settings.get("last_list_dir") or self._open_start_dir() or ""
        path, _ = QFileDialog.getOpenFileName(
            self, "Open shot list", start, "Shot list (*.txt);;All files (*.*)",
        )
        if path:
            self._load_list_file(path)

    def _apply_queue_layout(self) -> None:
        """Expanded panel, vertical 'Shots' tab when minimized, or fully removed."""
        if not self.queue_visible:
            self.queue_panel.setVisible(False)
        if not self.queue_visible:
            self.queue_panel.setVisible(False)
            notes_vis = hasattr(self, "notes_panel") and self.notes_panel.isVisible()
            self.splitter.setHandleWidth(5 if notes_vis else 0)
            return
        expanded = not self.queue_minimized
        self.queue_panel.setVisible(True)
        notes_vis = hasattr(self, "notes_panel") and self.notes_panel.isVisible()
        self.splitter.setHandleWidth(5 if (expanded or notes_vis) else 0)
        if expanded:
            # Splitter owns the width now — only clamp it
            self.queue_panel.setMinimumWidth(140)
            self.queue_panel.setMaximumWidth(16777215)
            self._q_vlayout.setContentsMargins(6, 8, 6, 8)
            # Coming back from the collapsed 32px tab: hand back the saved width
            # so the panel re-opens to its previous size instead of a sliver.
            if self._prev_minimized:
                saved = int(self._settings.get("queue_width", 220) or 220)
                self._set_splitter_width(saved)
        else:
            self.queue_panel.setFixedWidth(32)
            self._q_vlayout.setContentsMargins(3, 6, 3, 6)
            # Explicitly re-distribute the splitter so the canvas reclaims all
            # the width freed by collapsing the panel (a plain setFixedWidth
            # leaves the splitter handle where it was and the clip stays small).
            self.queue_panel.setMaximumWidth(32)
            self.splitter.setSizes(self._splitter_sizes(32, minimum=32))
            self.queue_panel.setMaximumWidth(16777215)
        for wdg in (
            self.lbl_queue_count, self.btn_q_add, self.btn_q_open,
            self.btn_q_save, self.btn_q_del, self.btn_q_clear,
            self.btn_q_thumbs, self.queue_list,
        ):
            wdg.setVisible(expanded)
        # Re-fit the clip into whatever space remains — both when minimized to
        # the thin tab and when fully removed — so the video fills the freed
        # width cleanly (keeps the user's zoom/pan, just re-fits the letterbox).
        try:
            self.canvas.update()
        except Exception:
            pass

    def _set_queue_minimized(self, on: bool) -> None:
        if bool(on) and not self.queue_minimized:
            # Remember the current expanded width before collapsing, so
            # re-expanding restores exactly this size (not a default one).
            self._settings["queue_width"] = int(self.queue_panel.width())
        self._prev_minimized = bool(self.queue_minimized)
        self.queue_minimized = bool(on)
        self._apply_queue_layout()
        self._settings["queue_minimized"] = self.queue_minimized
        self._schedule_save()

    def _apply_queue_side(self) -> None:
        """Reorders the splitter so the shot list sits left or right of the
        canvas, matching self.queue_side, and keeps the canvas stretchy."""
        notes = getattr(self, "notes_panel", None)
        if self.queue_side == "right":
            self.splitter.insertWidget(0, self.canvas)
            self.splitter.insertWidget(1, self.queue_panel)
            self.splitter.setStretchFactor(0, 1)
            self.splitter.setStretchFactor(1, 0)
        else:
            self.splitter.insertWidget(0, self.queue_panel)
            self.splitter.insertWidget(1, self.canvas)
            self.splitter.setStretchFactor(0, 0)
            self.splitter.setStretchFactor(1, 1)
        if notes is not None:
            self.splitter.insertWidget(2, notes)
            self.splitter.setStretchFactor(2, 0)
        self._apply_queue_layout()

    def _splitter_sizes(self, queue_w: int, minimum: int = 140) -> list:
        """Splitter pixel sizes in widget order for a given shot-list width."""
        total = max(self.splitter.width(), 300)
        notes = getattr(self, "notes_panel", None)
        notes_w = 0
        if notes is not None and notes.isVisible():
            notes_w = int(notes.width() or self._settings.get("notes_width", 230) or 230)
            notes_w = min(max(180, notes_w), max(180, total - 160))
        q_actual = int(min(max(minimum, queue_w), max(minimum, total - notes_w - 80))) if self.queue_visible else 0
        rest = max(80, total - q_actual - notes_w)
        if self.queue_side == "right":
            sizes = [rest, q_actual]
        else:
            sizes = [q_actual, rest]
        if notes is not None:
            sizes.append(notes_w)
        return sizes

    def _set_splitter_width(self, width: int) -> None:
        """Sets the shot-list panel to a real pixel width, giving the canvas
        the remaining space (avoids Qt normalizing oversized sizes down)."""
        self.splitter.setSizes(self._splitter_sizes(width))

    def _set_queue_side(self, side: str) -> None:
        """Moves the shot list to the left or right of the screen."""
        side = side if side in ("left", "right") else "left"
        if side == self.queue_side:
            return
        self.queue_side = side
        self._apply_queue_side()
        self._settings["queue_side"] = side
        self._schedule_save()

    def _queue_panel_context_menu(self, ev) -> None:
        """Context menu on the shot-list background."""
        self._build_queue_menu().exec(ev.globalPos())

    def _set_queue_visible(self, on: bool) -> None:
        self.queue_visible = bool(on)
        self._apply_queue_layout()
        act = getattr(self, "act_queue", None)
        if act is not None and act.isChecked() != self.queue_visible:
            act.blockSignals(True)
            act.setChecked(self.queue_visible)
            act.blockSignals(False)
        btn = getattr(self, "btn_toggle_shots", None)
        if btn is not None:
            btn.blockSignals(True)
            btn.setChecked(self.queue_visible)
            btn.setIcon(make_tool_icon("sidebar_left", on=self.queue_visible))
            btn.blockSignals(False)
        self._settings["queue_visible"] = self.queue_visible
        self._schedule_save()

    def _toggle_queue_panel(self, on: bool) -> None:
        self._set_queue_visible(on)

    def _on_queue_clicked(self, item: QListWidgetItem) -> None:
        mods = QApplication.keyboardModifiers()
        if mods & (Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.ControlModifier):
            return  # Windows-style range/toggle selection; don't switch clips
        idx = self.queue_list.row(item)
        if idx != self.queue_index:
            self._queue_open(idx)

    # -----------------------------------------------------------------------
    # File open handlers
    # -----------------------------------------------------------------------

    def open_video(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Open media", self._open_start_dir(),
            "Media (*.mp4 *.mov *.MP4 *.MOV *.png *.jpg *.jpeg *.bmp *.webp);;All files (*.*)"
        )
        if not paths:
            return
        self._set_queue(paths)

    def _open_video_path(self, path: str, strokes: dict | None = None) -> bool:
        try:
            count, fps, w, h = self.reader.open(path)
        except Exception as e:
            QMessageBox.critical(self, "Open failed", str(e))
            return False
        self._is_still = False
        self._still_bgr = None
        self.canvas.is_board = False
        if strokes is None:
            strokes = self._session_notes.pop(self._notes_key(path), None)
        else:
            self._session_notes.pop(self._notes_key(path), None)
        self._bind_new_project(path, count, fps, w, h, keep_strokes=strokes)
        self._settings["last_open_dir"] = str(Path(path).parent)
        self._push_recent("recent_open", path)
        return True

    def _on_stroke_finished_autosave(self) -> None:
        """First drawing on a fresh board immediately creates its autosave scene."""
        if not getattr(self.canvas, "is_board", False):
            return
        if getattr(self.project, "scene_path", None) or self.project.user_saved:
            return
        if self.project.annotated_frames():
            self._autosave_notes()

    def _colors(self) -> dict[str, str]:
        return THEMES.get(self._theme_name, THEMES["dark"])

    def _apply_theme(self) -> None:
        """Re-applies every registered stylesheet + painted chrome for the active theme."""
        c = self._colors()
        self.canvas.theme = dict(c)
        qss = (
            f"QMainWindow {{ background: {c['bg']}; }}"
            f"QWidget {{ color: {c['text']}; }}"
            f"QSplitter::handle {{ background: {c['border']}; }}"
            f"QMenuBar {{ background: {c['panel']}; color: {c['text']}; border-bottom: 1px solid {c['border']}; padding: 2px 6px; }}"
            f"QMenuBar::item {{ padding: 4px 10px; border-radius: 6px; }}"
            f"QMenuBar::item:selected {{ background: {c['card_hover']}; }}"
            f"QMenu {{ background: {c['wrap']}; color: {c['text']}; border: 1px solid {c['border']}; border-radius: 8px; padding: 4px; }}"
            f"QMenu::item {{ padding: 5px 18px; border-radius: 5px; }}"
            f"QMenu::item:selected {{ background: {c['accent']}; color: white; }}"
            f"QStatusBar {{ background: {c['panel']}; color: {c['subtext']}; border-top: 1px solid {c['border']}; }}"
            f"QToolTip {{ background: {c['card']}; color: {c['text']}; border: 1px solid {c['border']}; border-radius: 6px; padding: 4px 8px; }}"
        )
        self.setStyleSheet(qss)
        for fn in list(self._dyn_styles):
            try:
                fn()
            except Exception:
                pass
        for ob in self.findChildren(OnionButton):
            ob.update()
        self.canvas.update()

    def _bind_board_data(self, proj: Project, scene_path: str) -> bool:
        """Binds a saved media-less board scene (strokes over a blank page)."""
        if not proj.frame_count:
            return False
        self._is_still = False
        self._still_bgr = None
        self.canvas.is_board = True
        self._bind_new_project(
            "", max(proj.frame_count, 1), float(proj.fps or 24.0),
            int(proj.width or 1920), int(proj.height or 1080), keep_strokes=proj.strokes,
        )
        self.project.text_notes = list(getattr(proj, "text_notes", []))
        self.project.trim_cuts = list(getattr(proj, "trim_cuts", []))
        self.project.draft_cuts = list(getattr(proj, "draft_cuts", self.project.trim_cuts))
        self._tl_index = 0
        self._sync_trim_bar_bounds(sync_draft=False)
        if self.project.is_trimmed():
            self._show_timeline_index(0)
        self._refresh_marks()
        self._update_time_label()
        self.project.scene_path = scene_path
        self.project.user_saved = not is_autosave_name(scene_path)
        self._push_recent("recent_open", scene_path)
        self.setWindowTitle(f"{title_base()} — Drawing board  [{Path(scene_path).name}]")
        return True

    def _onion_depth_changed(self) -> None:
        self.canvas.onion_depth_prev = int(self.spin_onion_prev.value())
        self.canvas.onion_depth_next = int(self.spin_onion_next.value())
        self._settings["onion_depth_prev"] = self.canvas.onion_depth_prev
        self._settings["onion_depth_next"] = self.canvas.onion_depth_next
        if self.canvas.onion_enabled:
            self.canvas.update()

    def _onion_opacity_changed(self, v: int) -> None:
        self.canvas.onion_opacity = max(int(v), 5) / 100.0
        self._settings["onion_opacity"] = int(v)
        if self.canvas.onion_enabled:
            self.canvas.update()

    def _toggle_onion(self, on: bool) -> None:
        self.canvas.onion_enabled = bool(on)
        self._settings["onion"] = bool(on)
        if hasattr(self, "btn_onion"):
            self.btn_onion.setOn(bool(on))
        self.canvas.update()

    def _open_image_path(self, path: str, strokes: dict | None = None) -> bool:
        """Opens a still image (PNG/JPG/BMP/WEBP) as a single-frame drawable canvas."""
        bgr = cv2.imread(str(path), cv2.IMREAD_COLOR)
        if bgr is None:
            QMessageBox.critical(self, "Open failed", f"Could not read image:\n{path}")
            return False
        h, w = bgr.shape[:2]
        self._is_still = True
        self._still_bgr = bgr
        self.canvas.is_board = False
        if strokes is None:
            strokes = self._session_notes.pop(self._notes_key(path), None)
        else:
            self._session_notes.pop(self._notes_key(path), None)
        self._bind_new_project(path, 1, 24.0, w, h, keep_strokes=strokes)
        self._settings["last_open_dir"] = str(Path(path).parent)
        self._push_recent("recent_open", path)
        return True

    def save_scene(self) -> None:
        is_board = bool(getattr(self.canvas, "is_board", False)) and not self.project.path
        if not self.project.path and not is_board:
            QMessageBox.information(self, "Save scene", "Open a video first.")
            return
        folder = self._save_start_dir() or str(Path.home() / "Documents")
        name = (media_stem(self.project.path) if self.project.path else "board") + ".inkit"
        if (
            self.project.scene_path
            and Path(self.project.scene_path).is_file()
            and not is_autosave_name(self.project.scene_path)
            and not self._is_autosave_dir(Path(self.project.scene_path).parent)
        ):
            start = self.project.scene_path
        else:
            start = str(Path(folder) / name)
        path, _ = QFileDialog.getSaveFileName(
            self, "Save scene", start, "InkIt (*.inkit);;JSON (*.json)"
        )
        if not path:
            return
        if not path.lower().endswith(".inkit") and not path.lower().endswith(".json"):
            path += ".inkit"
        Path(path).write_text(json.dumps(self.project.to_json(), indent=2), encoding="utf-8")
        self.project.scene_path = path
        self.project.user_saved = True
        parent = str(Path(path).parent)
        if not self._is_autosave_dir(parent):
            self._settings["last_save_dir"] = parent
        self._push_recent("recent_saved", path)
        self.statusBar().showMessage(f"Scene saved: {path}")

    def open_scene(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Open scene", self._open_start_dir(), "InkIt (*.inkit);;JSON (*.json);;All files (*.*)"
        )
        if not path:
            return
        self._open_scene_path(path)

    def _supported_drop_paths(self, ev) -> list[str]:
        """All locally-dropped files InkIt understands, in drop order."""
        out: list[str] = []
        for url in ev.mimeData().urls():
            if not url.isLocalFile():
                continue
            p = url.toLocalFile()
            if Path(p).is_dir():
                seq = sequence_in_folder(p)
                if seq:
                    out.append(seq)
                continue
            if Path(p).suffix.lower() in (".mp4", ".mov", ".inkit", ".json") or _is_image_path(p) or is_sequence_path(p):
                out.append(p)
        return out

    def dragEnterEvent(self, ev: QDragEnterEvent) -> None:
        if self._supported_drop_paths(ev):
            ev.acceptProposedAction()

    def dragMoveEvent(self, ev) -> None:
        if self._supported_drop_paths(ev):
            ev.acceptProposedAction()

    def dropEvent(self, ev: QDropEvent) -> None:
        paths = self._supported_drop_paths(ev)
        if not paths:
            return
        # Only Explorer double-clicks replace the current clip. Dropping onto
        # the app never disturbs what is playing: with a clip open the files
        # are just added to the shot list; on a fresh window the first is
        # opened for immediate feedback.
        if self._clip_open():
            self._append_to_queue(paths)
        else:
            self._set_queue(paths)
        ev.acceptProposedAction()

    def _show_timeline_index(self, tl_idx: int) -> None:
        """Displays the frame at 0-based virtual timeline index `tl_idx`."""
        tot = self.project.timeline_length()
        if tot <= 0:
            self._show_source_frame(0, tl_idx=0)
            return
        tl = int(min(max(tl_idx, 0), tot - 1))
        self._tl_index = tl
        src = self.project.timeline_to_source(tl)
        self._show_source_frame(src, tl_idx=tl)

    def _show_frame(self, index: int) -> None:
        if self.project.is_trimmed():
            tl = self.project.source_to_timeline(index)
            if tl is None:
                a, b = self.project.active_range()
                clamped = int(min(max(index, a), b))
                tl = self.project.source_to_timeline(clamped)
                if tl is None:
                    tl = 0
                index = self.project.timeline_to_source(tl)
            self._tl_index = tl
            self._show_source_frame(index, tl_idx=tl)
            return
        last = max(self.project.frame_count - 1, 0)
        clamped = int(min(max(index, 0), last))
        self._tl_index = clamped
        self._show_source_frame(clamped, tl_idx=clamped)

    def _show_source_frame(self, index: int, tl_idx: int | None = None) -> None:
        if tl_idx is None:
            tl_idx = self._tl_index
        if getattr(self.canvas, "is_board", False):
            self.canvas.current_frame = index
            # Boards are pure drawing pages — never keep a media frame behind them
            if self.canvas.image is not None:
                self.canvas.set_frame_image(None)
            self.canvas.update()
            if self.slider.value() != tl_idx:
                self.slider.blockSignals(True)
                self.slider.setValue(tl_idx)
                self.slider.blockSignals(False)
            self._update_time_label()
            self._maybe_send_to_maya(index)
            self._push_app_frame(index)
            return
        if self._is_still and self._still_bgr is not None:
            self.canvas.current_frame = 0
            self.canvas.set_frame_image(bgr_to_qimage(self._still_bgr))
            if self.slider.value() != 0:
                self.slider.blockSignals(True)
                self.slider.setValue(0)
                self.slider.blockSignals(False)
            self._update_time_label()
            self._maybe_send_to_maya(0)
            self._push_app_frame(0)
            return
        if self.reader.cap is None:
            return
        bgr = self.reader.frame(index)
        self.canvas.current_frame = index
        if bgr is not None:
            self.canvas.set_frame_image(bgr_to_qimage(bgr))
        else:
            self.canvas.update()
        if self.slider.value() != tl_idx:
            self.slider.blockSignals(True)
            self.slider.setValue(tl_idx)
            self.slider.blockSignals(False)
        self._update_compare_frame(index)
        self._update_time_label()
        if not self.playing and not getattr(self, "_maya_sync_guard", False):
            self._sync_audio()
        self._maybe_send_to_maya(index)
        self._push_app_frame(index)


    # -----------------------------------------------------------------------
    # A/B compare (frame-locked second clip, wipe or side by side)
    # -----------------------------------------------------------------------

    # -----------------------------------------------------------------------
    # Non-destructive Non-Linear Multi-Cut Timeline Trim
    # -----------------------------------------------------------------------

    def _build_trim_bar(self) -> QWidget:
        bar = QWidget()
        bar.setObjectName("trimBar")
        outer = QVBoxLayout(bar)
        outer.setContentsMargins(10, 4, 10, 4)
        outer.setSpacing(4)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)
        lbl = QLabel("Cut / Trim:")
        lbl.setStyleSheet("color:#ffcc00; font-weight:bold;")
        top.addWidget(lbl)

        top.addWidget(QLabel("From"))
        self.spin_trim_in = QSpinBox()
        self.spin_trim_in.setRange(1, 1)
        self.spin_trim_in.setFixedWidth(74)
        self.spin_trim_in.setToolTip("First frame of cut (1-based)")
        top.addWidget(self.spin_trim_in)

        btn_in = QPushButton("[")
        btn_in.setFixedWidth(28)
        btn_in.setToolTip("Set From to current frame")
        btn_in.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_in.clicked.connect(lambda: self.spin_trim_in.setValue(self.project.display_frame(self.canvas.current_frame)))
        top.addWidget(btn_in)

        top.addWidget(QLabel("To"))
        self.spin_trim_out = QSpinBox()
        self.spin_trim_out.setRange(1, 1)
        self.spin_trim_out.setFixedWidth(74)
        self.spin_trim_out.setToolTip("Last frame of cut (1-based)")
        top.addWidget(self.spin_trim_out)

        btn_out = QPushButton("]")
        btn_out.setFixedWidth(28)
        btn_out.setToolTip("Set To to current frame")
        btn_out.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_out.clicked.connect(lambda: self.spin_trim_out.setValue(self.project.display_frame(self.canvas.current_frame)))
        top.addWidget(btn_out)

        self.btn_trim_add = QPushButton("+ Add Cut")
        self.btn_trim_add.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_trim_add.setToolTip("Append this cut to the connected non-linear timeline")
        self.btn_trim_add.clicked.connect(lambda _c=False: self._add_trim_cut())
        top.addWidget(self.btn_trim_add)

        self.btn_trim_apply = QPushButton("Use as Timeline")
        self.btn_trim_apply.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_trim_apply.setToolTip("Apply the staged cuts (or From–To range) as the active timeline")
        self.btn_trim_apply.clicked.connect(lambda _c=False: self._apply_trim_range())
        top.addWidget(self.btn_trim_apply)

        self.btn_trim_cancel = QPushButton("✕ Cancel Trim")
        self.btn_trim_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_trim_cancel.setToolTip("Restore full timeline and hide trim bar")
        self.btn_trim_cancel.clicked.connect(self._cancel_trim)
        top.addWidget(self.btn_trim_cancel)

        self.lbl_trim_info = QLabel("")
        top.addWidget(self.lbl_trim_info)
        top.addStretch(1)
        outer.addLayout(top)

        self.cut_strip = CutStripWidget(bar)
        self.cut_strip.setObjectName("cutStrip")
        self.cut_strip.reordered.connect(self._reorder_trim_cut)
        self.cut_strip.removed.connect(self._remove_trim_cut)
        self.cut_strip.selected.connect(self._select_trim_cut)
        outer.addWidget(self.cut_strip)

        def restyle() -> None:
            c = self._colors()
            bar.setStyleSheet(
                f"#trimBar {{ background: {c['panel']}; }}"
                f"#trimBar QLabel {{ color: {c['text']}; }}"
                f"#trimBar QSpinBox {{ background: {c['card']}; border: 1px solid {c['border']};"
                f" color: {c['text']}; padding: 3px 6px; border-radius: 4px; }}"
                f"#trimBar QPushButton {{ background: {c['card']}; border: 1px solid {c['border']};"
                f" color: {c['text']}; padding: 4px 10px; border-radius: 4px; }}"
                f"#trimBar QPushButton:hover {{ background: {c['card_hover']}; }}"
                f"#cutStrip {{ background: {c['list_bg']}; border: 1px solid {c['border']}; border-radius: 4px; }}"
                f"#cutPill {{ background: {c['card']}; border: 1px solid {c['border']}; border-radius: 4px; }}"
                f"#cutPill[active=\"true\"] {{ background: {c['accent']}; border-color: {c['accent']}; }}"
                f"#cutPill[active=\"true\"] QLabel {{ color: white; }}"
                f"#cutGrip, #cutArrow, #cutHint {{ color: {c['muted']}; }}"
                f"#trimBar QPushButton#cutRemove {{ background: transparent; border: none; padding: 0; border-radius: 3px; }}"
                f"#trimBar QPushButton#cutRemove:hover {{ background: {c['card_hover']}; }}"
            )
            lbl.setStyleSheet("color:#ffcc00; font-weight:bold;")
            self.lbl_trim_info.setStyleSheet(f"color: {c['muted']};")

        restyle()
        self._dyn_styles.append(restyle)
        bar.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        bar.setVisible(False)
        self._trim_bar = bar
        return bar

    def _refresh_draft_strip(self) -> None:
        """Updates the cut strip pills and info label from staged/active cuts without changing the active timeline."""
        n = max(int(self.project.frame_count or 1), 1)
        cuts = self.project._clamped_cuts()
        draft = list(self._draft_cuts)
        tot = max(self.project.timeline_length(), 1)
        trimmed = self.project.is_trimmed()
        cur_seg = self.project.active_cut_at(self._tl_index) if draft == cuts else None
        self.cut_strip.set_cuts(draft, active_idx=cur_seg[0] if cur_seg else None)
        if draft != cuts and draft:
            draft_tot = sum(b - a + 1 for a, b in draft)
            self.lbl_trim_info.setText(
                f"Staged: {draft_tot}f ({len(draft)} cut{'s' if len(draft) != 1 else ''}) — click Use as Timeline"
            )
        elif draft != cuts and not draft and trimmed:
            self.lbl_trim_info.setText("Staged: Full clip — click Use as Timeline")
        elif trimmed:
            self.lbl_trim_info.setText(
                f"Connected: {tot}f ({len(cuts)} cut{'s' if len(cuts) != 1 else ''}) of {n}f"
            )
        else:
            self.lbl_trim_info.setText(f"Full clip ({n}f)")

    @property
    def _draft_cuts(self) -> list[tuple[int, int]]:
        return self.project.draft_cuts

    @_draft_cuts.setter
    def _draft_cuts(self, cuts: list[tuple[int, int]]) -> None:
        self.project.draft_cuts = list(cuts)

    def _sync_trim_bar_bounds(self, sync_draft: bool = True) -> None:
        """Updates From/To spinboxes, virtual slider range, cut strip, and bar visibility."""
        if not hasattr(self, "_trim_bar"):
            return
        n = max(int(self.project.frame_count or 1), 1)
        last_disp = FIRST_FRAME + n - 1
        cuts = self.project._clamped_cuts()
        if sync_draft:
            self._draft_cuts = list(cuts)
        for sp in (self.spin_trim_in, self.spin_trim_out):
            sp.blockSignals(True)
            sp.setRange(FIRST_FRAME, last_disp)
            sp.blockSignals(False)
        src_cuts = self._draft_cuts if self._draft_cuts else cuts
        if src_cuts:
            self.spin_trim_in.setValue(FIRST_FRAME + src_cuts[-1][0])
            self.spin_trim_out.setValue(FIRST_FRAME + src_cuts[-1][1])
        else:
            self.spin_trim_in.setValue(FIRST_FRAME)
            self.spin_trim_out.setValue(last_disp)
        tot = max(self.project.timeline_length(), 1)
        self.slider.blockSignals(True)
        self.slider.setRange(0, tot - 1)
        self._tl_index = min(max(self._tl_index, 0), tot - 1)
        self.slider.setValue(self._tl_index)
        self.slider.blockSignals(False)
        self._refresh_draft_strip()
        if self.project.is_trimmed() or bool(self._draft_cuts):
            self._trim_bar.setVisible(True)
            if hasattr(self, "btn_trim"):
                self.btn_trim.setChecked(True)
        elif not self._trim_bar.isVisible() and hasattr(self, "btn_trim"):
            self.btn_trim.setChecked(False)

    def _toggle_trim_bar(self) -> None:
        if not hasattr(self, "_trim_bar"):
            return
        if self.project.frame_count <= 1 or self._is_still:
            if hasattr(self, "btn_trim"):
                self.btn_trim.setChecked(False)
            return
        show = not self._trim_bar.isVisible()
        self._trim_bar.setVisible(show)
        if hasattr(self, "btn_trim"):
            self.btn_trim.setChecked(show)
        if show:
            self._sync_trim_bar_bounds()
            self.spin_trim_in.setFocus()

    def _read_trim_inputs(self, start_1based: int | None = None, end_1based: int | None = None) -> tuple[int, int]:
        n = max(int(self.project.frame_count), 1)
        if start_1based is None:
            self.spin_trim_in.interpretText()
            start_1based = self.spin_trim_in.value()
        if end_1based is None:
            self.spin_trim_out.interpretText()
            end_1based = self.spin_trim_out.value()
        a = max(0, min(int(start_1based) - FIRST_FRAME, n - 1))
        b = max(a, min(int(end_1based) - FIRST_FRAME, n - 1))
        return a, b

    def _apply_trim_range(self, start_1based: int | None = None, end_1based: int | None = None) -> None:
        """Applies staged cuts (or From–To range when no cuts are staged) as the active timeline."""
        if self.project.frame_count <= 0:
            return
        n = int(self.project.frame_count)
        if start_1based is not None or end_1based is not None:
            a, b = self._read_trim_inputs(start_1based, end_1based)
            self.project.trim_cuts = [] if (a == 0 and b == n - 1) else [(a, b)]
            self._draft_cuts = list(self.project.trim_cuts)
        elif self._draft_cuts:
            self.project.trim_cuts = list(self._draft_cuts)
        else:
            a, b = self._read_trim_inputs()
            self.project.trim_cuts = [] if (a == 0 and b == n - 1) else [(a, b)]
            self._draft_cuts = list(self.project.trim_cuts)
        self._tl_index = 0
        self._sync_trim_bar_bounds(sync_draft=True)
        self._show_timeline_index(0)
        self._update_time_label()
        self._autosave_timer.start(250)
        if self.project.is_trimmed():
            cuts = self.project._clamped_cuts()
            tot = self.project.timeline_length()
            self.statusBar().showMessage(
                f"Active timeline: {tot} frames across {len(cuts)} cut{'s' if len(cuts) != 1 else ''}",
                3500,
            )
        else:
            self.statusBar().showMessage("Full timeline active", 2500)

    def _add_trim_cut(self, start_1based: int | None = None, end_1based: int | None = None) -> None:
        """Stages a cut segment (start..end) without changing the active timeline until Use as Timeline."""
        if self.project.frame_count <= 0:
            return
        a, b = self._read_trim_inputs(start_1based, end_1based)
        self._draft_cuts.append((a, b))
        self._refresh_draft_strip()
        self._autosave_timer.start(250)
        self.statusBar().showMessage(
            f"Staged cut {a + 1}–{b + 1} ({len(self._draft_cuts)} staged — click Use as Timeline)",
            3500,
        )

    def _reorder_trim_cut(self, old_idx: int, new_idx: int) -> None:
        """Reorders staged cuts during drag-and-drop without changing the active timeline yet."""
        if not (0 <= old_idx < len(self._draft_cuts) and 0 <= new_idx < len(self._draft_cuts)) or old_idx == new_idx:
            return
        item = self._draft_cuts.pop(old_idx)
        self._draft_cuts.insert(new_idx, item)
        self._refresh_draft_strip()
        self._autosave_timer.start(250)

    def _remove_trim_cut(self, idx: int) -> None:
        """Removes a staged cut pill without changing the active timeline until Use as Timeline."""
        if 0 <= idx < len(self._draft_cuts):
            self._draft_cuts.pop(idx)
            self._refresh_draft_strip()
            self._autosave_timer.start(250)

    def _select_trim_cut(self, idx: int) -> None:
        """Jumps playhead to the start of the clicked cut pill."""
        if not (0 <= idx < len(self._draft_cuts)):
            return
        if self._draft_cuts == self.project._clamped_cuts() and self.project.is_trimmed():
            offset = sum(b - a + 1 for a, b in self._draft_cuts[:idx])
            self._show_timeline_index(offset)
        else:
            self._show_frame(self._draft_cuts[idx][0])

    def _cancel_trim(self) -> None:
        """Clears all staged and active cuts, restores the full timeline, and hides the trim bar."""
        cur_src = self.canvas.current_frame
        self._draft_cuts = []
        self.project.trim_cuts = []
        if hasattr(self, "_trim_bar"):
            self._trim_bar.setVisible(False)
        if hasattr(self, "btn_trim"):
            self.btn_trim.setChecked(False)
        self._tl_index = cur_src
        self._sync_trim_bar_bounds()
        self._show_frame(cur_src)
        self._update_time_label()
        self._autosave_timer.start(250)
        self.statusBar().showMessage("Trim canceled — full timeline restored", 3000)

    def _build_compare_bar(self) -> QWidget:
        bar = QWidget()
        bar.setObjectName("compareBar")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(10, 2, 10, 2)
        lay.setSpacing(8)
        self.lbl_compare = QLabel("B: —")
        self.lbl_compare.setStyleSheet("color:#33d6ff; font-weight:bold;")
        lay.addWidget(self.lbl_compare)
        self._compare_btns: dict[str, QPushButton] = {}
        for key, text, tip in (("off", "A only", "Show A only (keep B loaded)"),
                               ("bonly", "B only", "Show B only, in A's frame (drawings stay visible)"),
                               ("wipe", "Wipe", "Wipe: A left of the split, B right"),
                               ("side", "Side by side", "A on the left, B on the right"),
                               ("overlay", "Overlay", "B over A at adjustable opacity")):
            b = QPushButton(text)
            b.setCheckable(True)
            b.setToolTip(tip)
            b.setStatusTip(tip)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c=False, k=key: self._set_compare_mode(k))
            lay.addWidget(b)
            self._compare_btns[key] = b
        self.sl_wipe = BoxSlider("Wipe", 0, 100, 50)
        self.sl_wipe.setToolTip("Wipe position — click or drag")
        self.sl_wipe.valueChanged.connect(self._set_compare_wipe)
        lay.addWidget(self.sl_wipe)
        self.sl_b_op = BoxSlider("B opacity", 0, 100, int(self._settings.get("compare_opacity", 50)))
        self.sl_b_op.setToolTip("B opacity over A — drag left/right or click to type")
        self.sl_b_op.valueChanged.connect(self._set_compare_opacity)
        self.canvas.compare_opacity = self.sl_b_op.value() / 100.0
        lay.addWidget(self.sl_b_op)
        btn_swap = QPushButton("Load B…")
        btn_swap.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_swap.clicked.connect(self.load_compare_clip)
        lay.addWidget(btn_swap)
        btn_close = QPushButton("✕")
        btn_close.setToolTip("Close compare")
        btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_close.clicked.connect(self.close_compare)
        lay.addWidget(btn_close)
        lay.addStretch(1)

        def restyle() -> None:
            c = self._colors()
            bar.setStyleSheet(
                f"#compareBar {{ background: {c['panel']}; }}"
                f"#compareBar QPushButton {{ background: {c['card']}; border: 1px solid {c['border']};"
                f" color: {c['text']}; padding: 4px 10px; border-radius: 4px; }}"
                f"#compareBar QPushButton:checked {{ background: {c['accent']}; border-color: {c['accent']}; color: white; }}"
                f"#compareBar QPushButton:hover {{ background: {c['card_hover']}; }}"
            )

        restyle()
        self._dyn_styles.append(restyle)
        bar.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        bar.setVisible(False)
        self._compare_bar = bar
        self.compare_reader = VideoReader()
        self.compare_path: str | None = None
        return bar

    def load_compare_clip(self, path: str | None = None) -> bool:
        """Loads clip B (video, sequence pattern or a frame of a sequence)."""
        if not self._clip_open() or self._is_still or getattr(self.canvas, "is_board", False):
            QMessageBox.information(self, "Compare A/B", "Open a video or image sequence (A) first.")
            return False
        if path is None:
            path, _ = QFileDialog.getOpenFileName(
                self, "Load clip B to compare", self._open_start_dir(),
                "Clips / sequences (*.mp4 *.mov *.MP4 *.MOV *.png *.jpg *.jpeg *.exr *.tif *.tiff);;All files (*.*)"
            )
            if not path:
                return False
        if not is_sequence_path(path) and Path(path).suffix.lower() in SEQUENCE_EXTS:
            path = sequence_pattern_for(path) or path
        try:
            if _is_image_path(path):
                raise RuntimeError("Pick a video or an image sequence frame for B.")
            self.compare_reader.open(path)
        except Exception as e:
            QMessageBox.critical(self, "Compare A/B", str(e))
            return False
        self.compare_path = path
        self.lbl_compare.setText(f"B: {Path(path).name}")
        self.canvas.compare_labels = (f"A  {media_stem(self.project.path)}", f"B  {media_stem(path)}")
        self._compare_bar.setVisible(True)
        if self.canvas.compare_mode == "off":
            self._set_compare_mode(self._settings.get("compare_mode", "wipe") if self._settings.get("compare_mode") in ("wipe", "side", "bonly", "overlay") else "wipe")
        else:
            self._set_compare_mode(self.canvas.compare_mode)
        return True

    def close_compare(self) -> None:
        self.compare_reader.close()
        self.compare_path = None
        self.canvas.compare_image = None
        self.canvas.compare_mode = "off"
        if hasattr(self, "_compare_bar"):
            self._compare_bar.setVisible(False)
        self.canvas._cache_key = None
        self.canvas.update()

    def _set_compare_opacity(self, v: int) -> None:
        self.canvas.compare_opacity = max(0, min(100, int(v))) / 100.0
        self._settings["compare_opacity"] = int(v)
        self._schedule_save()
        self.canvas.update()

    def _set_compare_mode(self, mode: str) -> None:
        if mode not in ("off", "bonly", "wipe", "side", "overlay"):
            mode = "off"
        self.canvas.compare_mode = mode
        if mode != "off":
            self._settings["compare_mode"] = mode
        for k, b in self._compare_btns.items():
            b.setChecked(k == mode)
        self.sl_wipe.setVisible(mode == "wipe")
        self.sl_b_op.setVisible(mode == "overlay")
        self.canvas._cache_key = None  # layout changed: rebuild stroke cache
        self._update_compare_frame(self.canvas.current_frame)
        self.canvas.update()

    def _cycle_compare_mode(self) -> None:
        if not self.compare_path:
            self.load_compare_clip()
            return
        order = ["wipe", "side", "overlay", "bonly", "off"]
        cur = self.canvas.compare_mode if self.canvas.compare_mode in order else "off"
        self._set_compare_mode(order[(order.index(cur) + 1) % len(order)])

    def _set_compare_wipe(self, v: int) -> None:
        self.canvas.compare_wipe = max(0, min(100, int(v))) / 100.0
        self.canvas.update()

    def compare_index_for(self, a_index: int) -> int:
        """B frame shown with A frame `a_index`: same number (B 1 = A 1), B holds its last frame."""
        b = int(a_index)
        return max(0, min(b, max(self.compare_reader.count - 1, 0)))

    def _update_compare_frame(self, a_index: int) -> None:
        if not self.compare_path or self.compare_reader.cap is None or self.canvas.compare_mode == "off":
            return
        bgr = self.compare_reader.frame(self.compare_index_for(a_index))
        self.canvas.compare_image = bgr_to_qimage(bgr) if bgr is not None else None

    # -----------------------------------------------------------------------
    # Typed review notes (per frame / range) + sidebar + review sheet
    # -----------------------------------------------------------------------

    def _build_notes_dock(self) -> None:
        """Right-side Review Notes sidebar inside the main splitter, matching Shots."""
        panel = QWidget()
        panel.setObjectName("review_notes_panel")
        panel.setMinimumWidth(180)
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(6, 8, 6, 8)
        lay.setSpacing(6)

        title_lbl = QLabel("Review Notes")
        lay.addWidget(title_lbl)

        row = QHBoxLayout()
        row.setSpacing(6)
        btns: list[QPushButton] = []
        for text, tip, slot in (
            ("+ Note", "Add a note on this frame or a range [N]", lambda: self.add_text_note()),
            ("Export…", "Export review notes & frames (CSV + HTML sheet with thumbnails)", lambda: self.export_review_sheet()),
        ):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.setStatusTip(tip)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(slot)
            row.addWidget(b)
            btns.append(b)
        row.addStretch(1)
        lay.addLayout(row)

        self.notes_list = QListWidget()
        self.notes_list.setWordWrap(True)
        self.notes_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.notes_list.customContextMenuRequested.connect(self._notes_context_menu)
        self.notes_list.itemClicked.connect(self._notes_jump)
        self.notes_list.itemActivated.connect(self._notes_jump)
        self.notes_list.itemDoubleClicked.connect(lambda it: self._edit_text_note(it.data(Qt.ItemDataRole.UserRole)))
        self.notes_list.installEventFilter(self)
        lay.addWidget(self.notes_list, 1)

        hint = QLabel("Click = jump · Double-click = edit · Del = remove")
        lay.addWidget(hint)

        def restyle_notes() -> None:
            c = self._colors()
            panel.setStyleSheet(f"QWidget#review_notes_panel {{ background: {c['panel']}; }}")
            title_lbl.setStyleSheet(f"color: {c['subtext']}; font-weight: 600; font-size: 12px; padding: 2px 2px;")
            for idx_b, b in enumerate(btns):
                if idx_b == 0:
                    b.setStyleSheet(
                        f"QPushButton {{ background: {c['accent']}; color: white; border: 1px solid #5b82ff; border-radius: 7px; padding: 5px 8px; font-weight: 600; }}"
                        "QPushButton:hover { background: #4c74ff; }"
                    )
                else:
                    b.setStyleSheet(
                        f"QPushButton {{ background: {c['card']}; color: {c['text']}; border: 1px solid {c['border']}; border-radius: 7px; padding: 5px 8px; }}"
                        f"QPushButton:hover {{ background: {c['card_hover']}; }}"
                    )
            self.notes_list.setStyleSheet(
                f"QListWidget {{ background: {c['list_bg']}; border: 1px solid {c['border']};"
                f" border-radius: 8px; color: {c['text']}; outline: none; font-size: 12px; padding: 4px; }}"
                f"QListWidget::item {{ padding: 6px 8px; border-radius: 6px; margin-bottom: 2px; }}"
                f"QListWidget::item:selected {{ background: {c['accent']}; color: white; }}"
                f"QListWidget::item:hover:!selected {{ background: {c['card_hover']}; }}"
            )
            hint.setStyleSheet(f"color: {c['muted']}; font-size: 10px;")

        restyle_notes()
        self._dyn_styles.append(restyle_notes)

        self.notes_panel = panel
        self.notes_dock = panel  # compatibility alias
        self.splitter.addWidget(panel)
        self.splitter.setStretchFactor(self.splitter.indexOf(panel), 0)

        visible = bool(self._settings.get("notes_panel", False))
        panel.setVisible(visible)
        self._notes_dock_visibility(visible)
        self._apply_queue_layout()
        self._rebuild_notes_list()

    def _notes_dock_visibility(self, vis: bool) -> None:
        if self.isVisible() or vis:
            self._settings["notes_panel"] = bool(vis)
        if hasattr(self, "act_notes_panel"):
            self.act_notes_panel.blockSignals(True)
            self.act_notes_panel.setChecked(bool(vis))
            self.act_notes_panel.blockSignals(False)
        btn = getattr(self, "btn_toggle_notes", None)
        if btn is not None:
            btn.blockSignals(True)
            btn.setChecked(bool(vis))
            btn.setIcon(make_tool_icon("sidebar_right", on=bool(vis)))
            btn.blockSignals(False)

    def _toggle_notes_dock(self, show: bool | None = None) -> None:
        if not hasattr(self, "notes_panel"):
            return
        show = (not self.notes_panel.isVisible()) if show is None else bool(show)
        self.notes_panel.setVisible(show)
        self._notes_dock_visibility(show)
        self._apply_queue_layout()
        if hasattr(self, "splitter"):
            cur_q = self.queue_panel.width() if self.queue_visible else 0
            self.splitter.setSizes(self._splitter_sizes(cur_q if not self.queue_minimized else 32, minimum=32 if self.queue_minimized else 140))
        self._settings["notes_panel"] = show
        self._schedule_save()

    def _note_label(self, n: dict) -> str:
        a = self.project.display_frame(n["start"])
        b = self.project.display_frame(n["end"])
        rng = f"{a}" if a == b else f"{a}–{b}"
        return f"{rng}    {n.get('text', '')}"

    def _rebuild_notes_list(self) -> None:
        if not hasattr(self, "notes_list"):
            return
        self.notes_list.blockSignals(True)
        self.notes_list.clear()
        cur = int(self.canvas.current_frame)
        for i, n in enumerate(self.project.text_notes):
            it = QListWidgetItem(self._note_label(n))
            it.setData(Qt.ItemDataRole.UserRole, i)
            if n["start"] <= cur <= n["end"]:
                f = it.font()
                f.setBold(True)
                it.setFont(f)
            self.notes_list.addItem(it)
        self.notes_list.blockSignals(False)

    def _notes_jump(self, item) -> None:
        i = item.data(Qt.ItemDataRole.UserRole)
        if i is None or not (0 <= int(i) < len(self.project.text_notes)):
            return
        self._show_frame(int(self.project.text_notes[int(i)]["start"]))

    def _notes_context_menu(self, pos) -> None:
        it = self.notes_list.itemAt(pos)
        menu = QMenu(self)
        if it is not None:
            i = int(it.data(Qt.ItemDataRole.UserRole))
            menu.addAction("Edit note…", lambda: self._edit_text_note(i))
            menu.addAction("Delete note", lambda: self._delete_text_note(i))
            menu.addSeparator()
        menu.addAction("Add note on current frame…", lambda: self.add_text_note())
        menu.addAction("Export review sheet…", self.export_review_sheet)
        menu.exec(self.notes_list.mapToGlobal(pos))

    def _notes_changed(self) -> None:
        self.project.text_notes.sort(key=lambda n: (n["start"], n["end"]))
        self._refresh_marks()
        self.canvas.update()
        self._autosave_timer.start(250)

    def add_text_note(self) -> None:
        """Adds a typed note; From/To default to the current frame (edit for a range)."""
        if not self._clip_open():
            self.statusBar().showMessage("Open a clip first")
            return
        start = FIRST_FRAME
        last = start + max(self.project.frame_count - 1, 0)
        cur = self.project.display_frame(self.canvas.current_frame)
        dlg = NoteDialog(self, start, last, cur, cur, "", "Add note")
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        a, b, text = dlg.result_values()
        if not text:
            return
        self.project.text_notes.append({"start": a - start, "end": b - start, "text": text})
        self._notes_changed()
        if hasattr(self, "notes_dock") and not self.notes_dock.isVisible():
            self._toggle_notes_dock(True)

    def _edit_text_note(self, i) -> None:
        if i is None or not (0 <= int(i) < len(self.project.text_notes)):
            return
        n = self.project.text_notes[int(i)]
        start = FIRST_FRAME
        last = start + max(self.project.frame_count - 1, 0)
        dlg = NoteDialog(self, start, last, n["start"] + start, n["end"] + start, n.get("text", ""), "Edit note")
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        a, b, text = dlg.result_values()
        if not text:
            self._delete_text_note(int(i))
            return
        n.update({"start": a - start, "end": b - start, "text": text})
        self._notes_changed()

    def _delete_text_note(self, i: int) -> None:
        if 0 <= int(i) < len(self.project.text_notes):
            del self.project.text_notes[int(i)]
            self._notes_changed()

    # -- shared frame renderer for review-sheet / frame exports -------------
    def _open_export_reader(self):
        """A private reader on the current media (never disturbs the viewport)."""
        if getattr(self.canvas, "is_board", False) or self._is_still:
            return None
        r = VideoReader()
        try:
            r.open(self.project.path)
        except Exception:
            return None
        return r

    def _render_export_frame(self, index: int, reader=None) -> np.ndarray:
        """BGR frame `index` with clip opacity, drawings and overlay burned in."""
        if getattr(self.canvas, "is_board", False):
            c = QColor(self.canvas.board_bg)
            base = np.zeros((int(self.project.height or 1080), int(self.project.width or 1920), 3), np.uint8)
            base[:] = (c.blue(), c.green(), c.red())
        elif self._is_still and self._still_bgr is not None:
            base = self._still_bgr.copy()
        else:
            bgr = reader.frame(index) if reader is not None else None
            base = bgr.copy() if bgr is not None else np.zeros((int(self.project.height or 1080), int(self.project.width or 1920), 3), np.uint8)
        clip_op = float(getattr(self.canvas, "clip_opacity", 1.0))
        if clip_op < 0.995 and not getattr(self.canvas, "is_board", False):
            fc = getattr(self.canvas, "fade_color", QColor("#ffffff"))
            c = QColor(fc.name(QColor.NameFormat.HexRgb) if hasattr(fc, "name") else str(fc))
            fade = np.array([c.blue(), c.green(), c.red()], dtype=np.float32)
            base = (base.astype(np.float32) * clip_op + fade * (1.0 - clip_op)).astype(np.uint8)
        nop = float(getattr(self.canvas, "notes_opacity", 1.0))
        aa = bool(self.canvas.antialias)
        strokes = self.project.strokes.get(index, [])
        if strokes:
            base = render_annotations_on_bgr(base, strokes, antialias=aa, notes_opacity=nop)
        if self.project.overlay_strokes:
            base = render_annotations_on_bgr(base, self.project.overlay_strokes, antialias=aa, notes_opacity=nop)
        return base

    def _review_rows(self) -> list[dict]:
        """One row per typed note, plus one per drawn frame without a typed note."""
        rows: list[dict] = []
        covered: set[int] = set()
        for n in self.project.text_notes:
            rows.append({"start": n["start"], "end": n["end"], "text": n.get("text", "")})
            covered.update(range(n["start"], n["end"] + 1))
        for f in self.project.annotated_frames():
            if f not in covered:
                rows.append({"start": f, "end": f, "text": ""})
        rows.sort(key=lambda r: (r["start"], r["end"]))
        return rows

    def export_annotated_frames(self, folder: str | None = None) -> list[str]:
        """Writes every drawn / noted frame as <stem>.<frame>.png (display frame
        numbers, drawings burned in) plus <stem>_contact_sheet.png."""
        if not self._clip_open():
            QMessageBox.information(self, "Export frames", "Open a clip first.")
            return []
        self.canvas._end()
        frames = sorted(set(self.project.annotated_frames()) | {int(n["start"]) for n in self.project.text_notes})
        if self.project.is_trimmed():
            cuts = self.project._clamped_cuts()
            frames = [f for f in frames if any(a <= f <= b for a, b in cuts)]
        if not frames:
            QMessageBox.information(self, "Export frames", "No drawn or noted frames to export yet.")
            return []
        if folder is None:
            start_dir = self._settings.get("last_export_dir") or self._save_start_dir() or str(Path.home())
            folder = QFileDialog.getExistingDirectory(self, "Export annotated frames to folder", start_dir)
            if not folder:
                return []
        out_dir = Path(folder)
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = media_stem(self.project.path)
        pad = max(4, len(str(self.project.display_frame(max(self.project.frame_count - 1, 0)))))
        reader = self._open_export_reader()
        prog = QProgressDialog("Exporting annotated frames…", "Cancel", 0, len(frames) + 1, self)
        prog.setWindowModality(Qt.WindowModality.WindowModal)
        prog.setMinimumDuration(300)
        written: list[str] = []
        tiles: list[tuple[np.ndarray, str]] = []
        try:
            for k, f in enumerate(frames):
                if prog.wasCanceled():
                    break
                prog.setValue(k)
                img = self._render_export_frame(f, reader)
                num = self.project.display_frame(f)
                dest = out_dir / f"{stem}.{num:0{pad}d}.png"
                if cv2.imwrite(str(dest), img):
                    written.append(str(dest))
                label = str(num)
                txt = " / ".join(n.get("text", "").strip() for n in self.project.notes_at(f) if n.get("text", "").strip())
                tiles.append((img, f"{label}   {txt}" if txt else label))
            if tiles:
                sheet = self._contact_sheet(tiles, title=Path(self.project.path).name if self.project.path else "Drawing board")
                cs = out_dir / f"{stem}_contact_sheet.png"
                if sheet.save(str(cs), "PNG"):
                    written.append(str(cs))
        finally:
            if reader is not None:
                reader.close()
            prog.close()
        self._settings["last_export_dir"] = str(out_dir)
        self._schedule_save()
        self.statusBar().showMessage(f"Exported {len(written)} files to {out_dir}", 5000)
        return written

    def _contact_sheet(self, tiles: list[tuple[np.ndarray, str]], title: str = "", cols: int = 4, tile_w: int = 480) -> QImage:
        """Grid of annotated thumbnails with frame numbers / notes underneath."""
        h0, w0 = tiles[0][0].shape[:2]
        tile_h = max(1, int(round(h0 * tile_w / max(w0, 1))))
        cols = max(1, min(cols, len(tiles)))
        rows = (len(tiles) + cols - 1) // cols
        gap, cap_h, head_h = 16, 44, 56
        W = cols * tile_w + (cols + 1) * gap
        H = head_h + rows * (tile_h + cap_h + gap) + gap
        sheet = QImage(W, H, QImage.Format.Format_RGB32)
        sheet.fill(QColor("#1a1a1c"))
        p = QPainter(sheet)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        f = QFont()
        f.setPixelSize(22)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor("#f2f3f7"))
        p.drawText(QRectF(gap, 0, W - 2 * gap, head_h), int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
                   f"{title}   ·   {len(tiles)} frames   ·   {time.strftime('%Y-%m-%d')}")
        f.setPixelSize(15)
        f.setBold(False)
        p.setFont(f)
        for i, (img, label) in enumerate(tiles):
            r, c = divmod(i, cols)
            x = gap + c * (tile_w + gap)
            y = head_h + r * (tile_h + cap_h + gap)
            thumb = cv2.resize(img, (tile_w, tile_h), interpolation=cv2.INTER_AREA)
            p.drawImage(QRectF(x, y, tile_w, tile_h), bgr_to_qimage(thumb))
            p.setPen(QColor("#33d6ff"))
            p.drawText(QRectF(x, y + tile_h + 4, tile_w, cap_h - 4),
                       int(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextWordWrap), label)
        p.end()
        return sheet

    def export_review_sheet(self, dest: str | None = None) -> str | None:
        """Writes <name>.csv and <name>.html (thumbnails embedded) for all notes."""
        if not self._clip_open():
            QMessageBox.information(self, "Review sheet", "Open a clip first.")
            return None
        self.canvas._end()
        rows = self._review_rows()
        if not rows:
            QMessageBox.information(self, "Review sheet", "No notes or drawings to export yet.")
            return None
        stem = media_stem(self.project.path) if self.project.path else "board"
        if dest is None:
            export_dir = self._settings.get("last_export_dir") or self._save_start_dir()
            default = str(Path(export_dir or Path.home()) / f"{stem}_review.html")
            dest, _ = QFileDialog.getSaveFileName(self, "Export review sheet", default, "HTML review sheet (*.html)")
            if not dest:
                return None
        if not dest.lower().endswith((".html", ".htm")):
            dest += ".html"
        html_path = Path(dest)
        csv_path = html_path.with_suffix(".csv")
        fps = float(self.project.fps or 24.0)
        reader = self._open_export_reader()
        prog = QProgressDialog("Building review sheet…", "Cancel", 0, len(rows), self)
        prog.setWindowModality(Qt.WindowModality.WindowModal)
        prog.setMinimumDuration(300)
        cards: list[str] = []
        try:
            with open(csv_path, "w", newline="", encoding="utf-8-sig") as fh:
                wr = csv.writer(fh)
                wr.writerow(["shot", "frame_start", "frame_end", "timecode", "note", "has_drawing"])
                for k, r in enumerate(rows):
                    if prog.wasCanceled():
                        return None
                    prog.setValue(k)
                    a, b = int(r["start"]), int(r["end"])
                    drawn = any(self.project.strokes.get(f) for f in range(a, b + 1))
                    da, db = self.project.display_frame(a), self.project.display_frame(b)
                    tc = format_time(a, fps)
                    wr.writerow([stem, da, db, tc, r["text"], "yes" if drawn else "no"])
                    img = self._render_export_frame(a, reader)
                    h, w = img.shape[:2]
                    tw = 480
                    th = max(1, int(round(h * tw / max(w, 1))))
                    thumb = cv2.resize(img, (tw, th), interpolation=cv2.INTER_AREA)
                    ok, buf = cv2.imencode(".jpg", thumb, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
                    src = "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode() if ok else ""
                    rng = f"{da}" if da == db else f"{da}–{db}"
                    cards.append(
                        f'<div class="card"><img src="{src}"><div class="meta"><b>{rng}</b>'
                        f'<span>{html.escape(tc)}</span>{"<i>drawing</i>" if drawn else ""}</div>'
                        f'<p>{html.escape(r["text"]).replace(chr(10), "<br>") or "<em>(drawing only)</em>"}</p></div>'
                    )
        finally:
            if reader is not None:
                reader.close()
            prog.close()
        title = html.escape(Path(self.project.path).name if self.project.path else "Drawing board")
        page = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>{title} — InkIt review</title><style>"
            "body{background:#1a1a1c;color:#e6e6ea;font-family:Segoe UI,Arial,sans-serif;margin:24px}"
            "h1{font-size:20px;margin:0 0 4px} .sub{color:#8a8a95;margin-bottom:18px}"
            ".grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(360px,1fr));gap:16px}"
            ".card{background:#24242a;border:1px solid #33343c;border-radius:8px;overflow:hidden}"
            ".card img{width:100%;display:block;background:#000}"
            ".meta{display:flex;gap:12px;align-items:center;padding:8px 12px 0;color:#8a8a95}"
            ".meta b{color:#33d6ff;font-size:15px} .meta i{color:#ffcc00;font-style:normal}"
            "p{margin:6px 12px 12px;line-height:1.4} em{color:#777}"
            "@media print{body{background:#fff;color:#000}.card{break-inside:avoid;background:#fff}}"
            "</style></head><body>"
            f"<h1>{title}</h1><div class='sub'>{len(rows)} notes · {fps:g} fps · frames "
            f"{self.project.display_frame(0)}–{self.project.display_frame(max(self.project.frame_count - 1, 0))}"
            f" · exported {time.strftime('%Y-%m-%d %H:%M')}</div>"
            f"<div class='grid'>{''.join(cards)}</div></body></html>"
        )
        html_path.write_text(page, encoding="utf-8")
        self._settings["last_export_dir"] = str(html_path.parent)
        self._schedule_save()
        self.statusBar().showMessage(f"Review sheet saved: {html_path.name} + {csv_path.name}", 5000)
        return str(html_path)

    def _prompt_goto_frame(self) -> None:
        """Type a frame NUMBER (first frame = 1) to jump to."""
        if self.project.frame_count <= 0:
            return
        start = FIRST_FRAME
        cur = self.project.display_frame(self.canvas.current_frame)
        val, ok = QInputDialog.getInt(
            self, "Go to frame", "Frame number:", cur, start, start + self.project.frame_count - 1, 1
        )
        if ok:
            self._show_frame(int(val) - start)

    def _update_time_label(self) -> None:
        start = FIRST_FRAME
        f = self.canvas.current_frame
        n = max(self.project.frame_count - 1, 0)
        fps = self.project.fps or 24.0
        trimmed = self.project.is_trimmed()
        if self.time_mode == "frames":
            if trimmed:
                tot = max(self.project.timeline_length(), 1)
                tl_disp = self._tl_index + start
                src_disp = f + start
                self.lbl_time.setText(f"Frame {tl_disp} / {tot} (src {src_disp})")
                self.canvas.frame_overlay_text = f"{tl_disp} ({src_disp})"
            else:
                self.lbl_time.setText(f"Frame {f + start} / {n + start}")
                self.canvas.frame_overlay_text = f"{f + start}"
        else:
            if trimmed:
                tot = max(self.project.timeline_length() - 1, 0)
                t = format_time(max(0, self._tl_index), fps)
                self.lbl_time.setText(f"{t}  /  {format_time(tot, fps)}")
            else:
                t = format_time(f, fps)
                self.lbl_time.setText(f"{t}  /  {format_time(n, fps)}")
            self.canvas.frame_overlay_text = t
        if getattr(self.canvas, "frame_overlay", False):
            self.canvas.update()
        if hasattr(self, "notes_dock") and self.notes_dock.isVisible() and getattr(self, "_notes_bold_frame", None) != f:
            self._notes_bold_frame = f
            self._rebuild_notes_list()
        self._update_maya_status_indicator()

    def _toggle_time_mode(self) -> None:
        self.time_mode = "time" if self.time_mode == "frames" else "frames"
        self._settings["time_mode"] = self.time_mode
        self._update_time_label()
        self._schedule_save()

    def _toggle_frame_overlay(self, on: bool) -> None:
        self.canvas.frame_overlay = bool(on)
        self._settings["frame_overlay"] = bool(on)
        self._update_time_label()
        self.canvas.update()
        self._schedule_save()

    def _update_maya_status_indicator(self) -> None:
        if not hasattr(self, "_maya_status"):
            return
        on = bool(self._settings.get("maya_sync", False))
        if on:
            self._maya_status.setText("● Sync")
            self._maya_status.setStyleSheet("padding: 2px 10px; border-radius: 3px; font-weight: 600; background: #2ecc71; color: #111114;")
            self._maya_status.setToolTip("Maya is connected — sync ON (initiated from Maya) · click to check/install the InkIt shelf button in Maya")
        else:
            self._maya_status.setText("○ Sync")
            self._maya_status.setStyleSheet("padding: 2px 10px; border-radius: 3px; font-weight: 600; background: #3a3a42; color: #bbbbbb;")
            self._maya_status.setToolTip("Waiting for Maya — run maya_inkit_sync.py in Maya to connect · click to check/install the InkIt shelf button in Maya")

    # -- Maya live sync (per-shot offset) --------------------------------
    def _send_maya_message(self, msg: str) -> bool:
        try:
            import socket
            s = socket.socket()
            s.settimeout(0.04)
            s.connect(("127.0.0.1", int(self._maya_send_port)))
            s.sendall((msg + "\n").encode())
            s.close()
            return True
        except Exception:
            return False

    def _on_maya_status_clicked(self, ev=None) -> None:
        """Clicking Sync deploys the script and puts the button on Maya's
        currently selected shelf (Custom, My Animation, … — whatever is active)."""
        wait = QProgressDialog("Checking Maya and installing InkIt Sync on current shelf…", None, 0, 0, self)
        wait.setWindowTitle("InkIt Sync")
        wait.setWindowModality(Qt.WindowModality.WindowModal)
        wait.setMinimumDuration(0)
        wait.setCancelButton(None)
        wait.setAutoClose(False)
        wait.setAutoReset(False)
        wait.show()
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        QApplication.processEvents()
        try:
            ok, detail = self._install_maya_on_current_shelf()
        finally:
            QApplication.restoreOverrideCursor()
            wait.close()
            wait.deleteLater()
        self._update_maya_status_indicator()
        self.statusBar().showMessage(detail, 6000)
        if not ok:
            QMessageBox.warning(self, "InkIt Sync", detail)

    def _is_maya_shelf_installed(self) -> bool:
        """True if the InkIt shelf button is present in the running Maya UI
        (live query on current shelf). Falls back to a disk check when Maya can't be queried."""
        live = self._live_maya_shelf_has_inkit(current_only=True)
        if live is not None:
            return live
        return self._disk_maya_shelf_installed()

    def _disk_maya_shelf_installed(self) -> bool:
        """True if the InkIt shelf button exists in the shelf files of the
        running Maya version (falls back to any installed version)."""
        try:
            import pathlib
            maya_docs = pathlib.Path.home() / "Documents" / "maya"
            if not maya_docs.is_dir():
                return False
            versions = self._maya_versions()
            if not versions:
                return False
            runv = self._running_maya_version()
            if runv:
                running = [pp for pp in versions if pp.name == runv]
                if running:
                    versions = running
            for ver in versions:
                shelf_dir = ver / "prefs" / "shelves"
                if not shelf_dir.is_dir():
                    continue
                for sf in shelf_dir.glob("shelf_*.mel"):
                    try:
                        if "maya_inkit_sync" in sf.read_text(encoding="utf-8", errors="ignore"):
                            return True
                    except Exception:
                        pass
            return False
        except Exception:
            return False

    def _is_maya_running(self) -> bool:
        try:
            out = subprocess.check_output("tasklist", text=True, errors="ignore")
            return "maya.exe" in out.lower()
        except Exception:
            return False

    def _maya_versions(self) -> list:
        """Installed Maya version dirs (e.g. .../maya/2026) under Documents/maya."""
        try:
            import pathlib
            maya_docs = pathlib.Path.home() / "Documents" / "maya"
            if not maya_docs.is_dir():
                return []
            return [pp for pp in maya_docs.iterdir() if pp.is_dir() and pp.name[0].isdigit()]
        except Exception:
            return []

    def _running_maya_version(self):
        """Returns the version (e.g. '2026') of the running maya.exe, or None."""
        try:
            kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if hasattr(subprocess, "CREATE_NO_WINDOW") else {}
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-Process maya -ErrorAction SilentlyContinue).Path"],
                text=True, errors="ignore", **kwargs,
            )
        except Exception:
            out = ""
        for line in (out or "").splitlines():
            low = line.strip().lower()
            if not low:
                continue
            idx = low.find("maya")
            while idx != -1:
                tail = low[idx + 4: idx + 8]
                if tail.isdigit():
                    return tail
                idx = low.find("maya", idx + 1)
        return None

    def _send_commandport(self, payload: str) -> bool:
        """Sends a python payload to Maya's commandPort (any known port)."""
        try:
            import socket
            for port in (7002, 7001, 7721, 6008, 7003, 7004):
                try:
                    sc = socket.socket()
                    sc.settimeout(0.12)
                    sc.connect(("127.0.0.1", port))
                    sc.sendall((payload + "\n").encode())
                    sc.close()
                    return True
                except Exception:
                    continue
            return False
        except Exception:
            return False

    def _wait_maya_answer_file(self, path: str, timeout: float = 1.5) -> str | None:
        """Poll a Maya-written answer file without freezing the UI."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            QApplication.processEvents()
            if os.path.isfile(path):
                try:
                    with open(path, encoding="utf-8") as fh:
                        return fh.read().strip()
                except Exception:
                    return None
            time.sleep(0.02)
        return None

    def _maya_script_paths(self) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, pathlib.Path]:
        """(sync.py, bootstrap.py, icon, shared scripts dir)."""
        if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
            app_dir = pathlib.Path(sys._MEIPASS)
        else:
            app_dir = pathlib.Path(__file__).resolve().parent
        src = app_dir / "maya_inkit_sync.py"
        boot = app_dir / "inkit_bootstrap.py"
        icon = app_dir / "shelf_icon.png"
        if not icon.is_file():
            icon = app_dir / "icon.png"
        scripts = pathlib.Path.home() / "Documents" / "maya" / "scripts"
        return src, boot, icon, scripts

    _INKIT_USERSETUP_MARK_A = "# >>> InkIt Sync (auto) >>>"
    _INKIT_USERSETUP_MARK_B = "# <<< InkIt Sync <<<"
    _INKIT_USERSETUP_PY = (
        "# >>> InkIt Sync (auto) >>>\n"
        "def _inkit_boot():\n"
        "    try:\n"
        "        import sys, os\n"
        "        d = os.path.join(os.path.expanduser('~'), 'Documents', 'maya', 'scripts')\n"
        "        if d not in sys.path:\n"
        "            sys.path.insert(0, d)\n"
        "        import inkit_bootstrap\n"
        "        inkit_bootstrap.ensure_port()\n"
        "        inkit_bootstrap.install_shelf()\n"
        "    except Exception:\n"
        "        pass\n"
        "try:\n"
        "    import maya.utils as _inkit_utils\n"
        "    _inkit_utils.executeDeferred(_inkit_boot)\n"
        "except Exception:\n"
        "    _inkit_boot()\n"
        "# <<< InkIt Sync <<<\n"
    )
    _INKIT_USERSETUP_MEL_A = "// >>> InkIt Sync (auto) >>>"
    _INKIT_USERSETUP_MEL_B = "// <<< InkIt Sync <<<"
    _INKIT_USERSETUP_MEL = (
        "// >>> InkIt Sync (auto) >>>\n"
        "catch (`commandPort -n \":7002\" -stp \"python\" -eo false`);\n"
        "// <<< InkIt Sync <<<\n"
    )

    def _splice_marked_block(self, text: str, start: str, end: str, block: str) -> str:
        raw = text or ""
        if start in raw and end in raw:
            i, j = raw.find(start), raw.find(end)
            if 0 <= i < j:
                return raw[:i] + block + raw[j + len(end):].lstrip("\n")
        if raw.strip():
            return raw.rstrip() + "\n\n" + block
        return block

    def _maya_script_dirs(self) -> list:
        maya_docs = pathlib.Path.home() / "Documents" / "maya"
        dirs = [maya_docs / "scripts"]
        try:
            for ver in maya_docs.iterdir():
                if ver.is_dir() and ver.name[:1].isdigit():
                    dirs.append(ver / "scripts")
        except Exception:
            pass
        return dirs

    def _deploy_maya_script_files(self) -> tuple[bool, str]:
        """Copy sync + bootstrap + icon, and hook userSetup so Maya always listens."""
        src, boot, icon_src, scripts = self._maya_script_paths()
        if not src.is_file():
            return False, "maya_inkit_sync.py is missing next to InkIt."
        if not boot.is_file():
            return False, "inkit_bootstrap.py is missing next to InkIt."
        maya_docs = pathlib.Path.home() / "Documents" / "maya"
        if not maya_docs.is_dir():
            return False, "Maya not found at Documents/maya — is Maya installed?"
        try:
            for d in self._maya_script_dirs():
                d.mkdir(parents=True, exist_ok=True)
                (d / "maya_inkit_sync.py").write_bytes(src.read_bytes())
                (d / "inkit_bootstrap.py").write_bytes(boot.read_bytes())
                if icon_src.is_file():
                    (d / "InkIt.png").write_bytes(icon_src.read_bytes())
                py = d / "userSetup.py"
                old = py.read_text(encoding="utf-8", errors="ignore") if py.is_file() else ""
                py.write_text(
                    self._splice_marked_block(
                        old, self._INKIT_USERSETUP_MARK_A, self._INKIT_USERSETUP_MARK_B,
                        self._INKIT_USERSETUP_PY,
                    ),
                    encoding="utf-8",
                )
                mel = d / "userSetup.mel"
                oldm = mel.read_text(encoding="utf-8", errors="ignore") if mel.is_file() else ""
                mel.write_text(
                    self._splice_marked_block(
                        oldm, self._INKIT_USERSETUP_MEL_A, self._INKIT_USERSETUP_MEL_B,
                        self._INKIT_USERSETUP_MEL,
                    ),
                    encoding="utf-8",
                )
        except Exception as e:
            return False, f"Could not copy the Maya script:\n{e}"
        return True, str(scripts)

    def _install_payload(self) -> str:
        return (
            "try:\n"
            "    import sys, os, importlib\n"
            "    d = os.path.join(os.path.expanduser('~'), 'Documents', 'maya', 'scripts')\n"
            "    if d not in sys.path:\n"
            "        sys.path.insert(0, d)\n"
            "    import inkit_bootstrap\n"
            "    importlib.reload(inkit_bootstrap)\n"
            "    inkit_bootstrap.run()\n"
            "except Exception as _e:\n"
            "    import os, tempfile\n"
            "    p = os.path.join(tempfile.gettempdir(), 'inkit_shelf_install.txt')\n"
            "    open(p, 'w', encoding='utf-8').write(f'0 error {_e}')\n"
        )

    def _wake_maya_via_command_line(self) -> None:
        """If Maya is open but has no commandPort, drive its MEL command line."""
        mel = 'python("import sys,os;d=os.path.join(os.path.expanduser(\'~\'),\'Documents\',\'maya\',\'scripts\');sys.path.insert(0,d) if d not in sys.path else None;import inkit_bootstrap;import importlib;importlib.reload(inkit_bootstrap);inkit_bootstrap.run()")'
        try:
            QGuiApplication.clipboard().setText(mel)
        except Exception:
            pass
        ps = r"""
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class InkitWin {
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int n);
}
"@
$proc = Get-Process maya -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne [IntPtr]::Zero } | Select-Object -First 1
if (-not $proc) { exit 2 }
$hwnd = $proc.MainWindowHandle
[InkitWin]::ShowWindow($hwnd, 9) | Out-Null
[InkitWin]::SetForegroundWindow($hwnd) | Out-Null
Start-Sleep -Milliseconds 200
$root = [System.Windows.Automation.AutomationElement]::FromHandle($hwnd)
if (-not $root) { exit 3 }
$cond = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::Edit)
$edits = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
$best = $null
$bestY = -1.0
foreach ($e in $edits) {
    $r = $e.Current.BoundingRectangle
    if ($r.Width -lt 160) { continue }
    if ($r.Height -gt 36) { continue }
    if ($r.Y -gt $bestY) { $best = $e; $bestY = $r.Y }
}
if ($null -eq $best) { exit 4 }
$best.SetFocus() | Out-Null
Start-Sleep -Milliseconds 80
[System.Windows.Forms.SendKeys]::SendWait("^a")
Start-Sleep -Milliseconds 40
[System.Windows.Forms.SendKeys]::SendWait("^v")
Start-Sleep -Milliseconds 80
[System.Windows.Forms.SendKeys]::SendWait("{ENTER}")
"""
        kwargs = {}
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps],
                timeout=8, **kwargs,
            )
        except Exception:
            pass

    def _install_maya_on_current_shelf(self) -> tuple[bool, str]:
        """Deploy files, wake Maya if needed, check and put the button on the current active shelf."""
        import tempfile
        ok, info = self._deploy_maya_script_files()
        if not ok:
            return False, info
        if not self._is_maya_running():
            return True, (
                "Maya scripts installed. When you open Maya, the InkIt Sync button "
                "will appear on your active shelf."
            )
        ans = os.path.join(tempfile.gettempdir(), "inkit_shelf_install.txt")
        try:
            if os.path.exists(ans):
                os.remove(ans)
        except Exception:
            pass
        payload = self._install_payload()
        sent = self._send_commandport(payload)
        if not sent:
            self._wake_maya_via_command_line()
            QApplication.processEvents()
            time.sleep(0.35)
            QApplication.processEvents()
            sent = self._send_commandport(payload)
        reply = self._wait_maya_answer_file(ans, timeout=2.5)
        if reply:
            parts = reply.split(maxsplit=2)
            status_code = parts[0] if len(parts) > 0 else "0"
            action = parts[1] if len(parts) > 1 else ""
            shelf = parts[2] if len(parts) > 2 else "current shelf"
            if status_code == "1":
                if action == "exists":
                    return True, f"InkIt Sync is already installed on Maya shelf “{shelf}”. Click the InkIt button there to sync."
                elif action == "created":
                    return True, f"Installed InkIt Sync and created shelf button on Maya shelf “{shelf}”. Click the InkIt button there to sync."
                else:
                    return True, f"Installed on Maya shelf “{shelf}”. Click the InkIt button there to sync."
            elif status_code == "0" and action == "error":
                return False, f"Error installing in Maya: {shelf}"
        if self._is_maya_running():
            return False, (
                "Maya is open, but its connection port is not active in this session yet.\n\n"
                "To activate it in this open Maya session, run this in Maya's Script Editor (Python):\n"
                "import inkit_bootstrap; inkit_bootstrap.run()\n\n"
                "(The scripts and userSetup are already installed, so all future Maya launches will connect automatically)."
            )
        return True, (
            "Maya scripts are installed. When you open Maya, InkIt appears on "
            "whatever shelf is active — then click the InkIt button to sync."
        )

    def _live_maya_shelf_has_inkit(self, current_only: bool = True):
        """Asks the running Maya (via its python commandPort) whether an InkIt
        shelf button exists right now on the active shelf (or any shelf if current_only=False).
        Returns True/False, or None if Maya can't answer (not running / port not open)."""
        import os
        import tempfile
        ans = os.path.join(tempfile.gettempdir(), "inkit_shelf_answer.txt")
        ans_fw = ans.replace("\\", "/")
        try:
            if os.path.exists(ans):
                os.remove(ans)
        except Exception:
            pass
        if current_only:
            payload = (
                "import os,tempfile\n"
                "import maya.cmds as _c\n"
                "_f = False\n"
                "try:\n"
                "    _t = _c.shelfTabLayout('ShelfLayout', q=True, selectTab=True)\n"
                "    if _t:\n"
                "        for _k in (_c.shelfLayout(_t, q=True, childArray=True) or []):\n"
                "            try:\n"
                "                if (_c.shelfButton(_k, q=True, annotation=True) or '') == 'InkIt Sync':\n"
                "                    _f = True\n"
                "                    break\n"
                "            except Exception:\n"
                "                pass\n"
                "except Exception:\n"
                "    pass\n"
                f"open(r'{ans_fw}', 'w', encoding='utf-8').write('1' if _f else '0')\n"
            )
        else:
            payload = (
                "import os,tempfile\n"
                "import maya.cmds as _c\n"
                "_f = False\n"
                "try:\n"
                "    for _t in (_c.shelfTabLayout('ShelfLayout', q=True, childArray=True) or []):\n"
                "        for _k in (_c.shelfLayout(_t, q=True, childArray=True) or []):\n"
                "            try:\n"
                "                if (_c.shelfButton(_k, q=True, annotation=True) or '') == 'InkIt Sync':\n"
                "                    _f = True\n"
                "                    break\n"
                "            except Exception:\n"
                "                pass\n"
                "        if _f:\n"
                "            break\n"
                "except Exception:\n"
                "    pass\n"
                f"open(r'{ans_fw}', 'w', encoding='utf-8').write('1' if _f else '0')\n"
            )
        if not self._send_commandport(payload):
            return None
        reply = self._wait_maya_answer_file(ans, timeout=0.8)
        if reply is None:
            return None
        return reply.strip() == "1"

    def _push_maya_shelf_button(self) -> bool:
        """Adds the InkIt button to Maya's currently active shelf using the
        already-loaded maya_inkit_sync module — no import, so no sync window is
        opened and no sync is started. Confirms via the live query."""
        import time
        payload = (
            "import sys as _s\n"
            "_m = _s.modules.get('maya_inkit_sync')\n"
            "if _m is not None:\n"
            "    try:\n"
            "        _m._ensure_active_shelf_button()\n"
            "    except Exception:\n"
            "        pass\n"
        )
        if not self._send_commandport(payload):
            return False
        for _ in range(40):
            if self._live_maya_shelf_has_inkit(current_only=True):
                return True
            QApplication.processEvents()  # keep the 6005 sync port accepting while polling
            time.sleep(0.02)
        return False

    def _try_load_maya_sync_via_commandport(self) -> bool:
        """Re-runs maya_inkit_sync inside a live Maya session via its python
        commandPort — opens the InkIt Sync window and refreshes the shelf.
        The payload must be plain Python: the port is opened with
        sourceType='python' (MEL-style python("...") wrappers fail there)."""
        import socket
        if not self._is_maya_running():
            return False
        payload = b"import sys;sys.modules.pop('maya_inkit_sync',None);import maya_inkit_sync\n"
        for port in (7002, 7001, 7721, 6008, 7003, 7004):
            sc = None
            try:
                sc = socket.socket()
                sc.settimeout(0.25)
                sc.connect(("127.0.0.1", port))
                sc.sendall(payload)
                return True
            except Exception:
                continue
            finally:
                try:
                    if sc is not None:
                        sc.close()
                except Exception:
                    pass
        return False

    def _is_maya_reachable(self) -> bool:
        try:
            import socket
            s = socket.socket()
            s.settimeout(0.08)
            s.connect(("127.0.0.1", int(self._maya_send_port)))
            s.close()
            return True
        except:
            return False

    def _ensure_maya_shelf_installed(self, silent=False) -> bool:
        """Back-compat wrapper: current-shelf install only, no new InkIt tab."""
        ok, detail = self._install_maya_on_current_shelf()
        if not silent and not ok:
            QMessageBox.warning(self, "InkIt Sync", detail)
        return ok

    def _send_maya_message_retry(self, msg: str, attempts: int = 8) -> None:
        """Sends until Maya accepts it (its send port may still be binding)."""
        if not self._is_maya_running():
            return
        for _ in range(attempts):
            if self._send_maya_message(msg):
                return
            QApplication.processEvents()  # keep the sync port accepting while retrying
            time.sleep(0.05)

    def _toggle_maya_sync(self, on: bool) -> None:
        self._settings["maya_sync"] = bool(on)
        if on:
            # Open/refresh the InkIt Sync window inside a running Maya (no-op
            # when Maya is closed — the shelf button covers that case).
            self._try_load_maya_sync_via_commandport()
            # InkIt must listen on its port so Maya frames land here.
            self._start_maya_server()
            # Maya may still be binding its send port after the reload above.
            self._send_maya_message_retry(f"SYNC {int(bool(on))}")
        else:
            self._stop_maya_server()
            if not getattr(self, "_maya_sync_guard", False):
                self._send_maya_message("SYNC 0")
        self._update_maya_status_indicator()
        self._schedule_save()

    def _start_maya_server(self, silent: bool = False) -> None:
        if self._maya_server is not None:
            return
        try:
            from PySide6.QtNetwork import QTcpServer, QHostAddress
        except Exception as e:
            if not silent:
                QMessageBox.warning(self, "Maya Sync", f"QtNetwork not available:\n{e}")
            if hasattr(self, "act_maya_sync"):
                self.act_maya_sync.setChecked(False)
            return
        srv = QTcpServer(self)
        if not srv.listen(QHostAddress.SpecialAddress.LocalHost, int(self._maya_port)):
            if not silent:
                QMessageBox.warning(self, "Maya Sync", f"Can't listen on port {self._maya_port}:\n{srv.errorString()}")
            if hasattr(self, "act_maya_sync"):
                self.act_maya_sync.setChecked(False)
            return
        srv.newConnection.connect(self._handle_maya_connection)
        self._maya_server = srv
        self._update_maya_status_indicator()
        if not silent:
            self.statusBar().showMessage(f"Maya Sync ON  (port {self._maya_port}  offset {self._maya_offset}  Maya {self._maya_offset + FIRST_FRAME}=InkIt {FIRST_FRAME})", 4000)

    def _stop_maya_server(self) -> None:
        if self._maya_server is not None:
            try:
                self._maya_server.close()
                self._maya_server.deleteLater()
            except Exception:
                pass
            self._maya_server = None
        self._update_maya_status_indicator()
        self.statusBar().showMessage("Maya Sync OFF", 2000)

    def _handle_maya_connection(self) -> None:
        if self._maya_server is None:
            return
        sock = self._maya_server.nextPendingConnection()
        if sock is None:
            return
        sock.readyRead.connect(lambda s=sock: self._read_maya_socket(s))
        sock.disconnected.connect(sock.deleteLater)
        # data may already be available
        try:
            if sock.bytesAvailable():
                self._read_maya_socket(sock)
        except Exception:
            pass

    def _goto_drawing(self, direction: int) -> None:
        """Jump to the next/previous drawing (annotated frame) in the project."""
        try:
            frames = self.project.annotated_frames()
            if not frames:
                self.statusBar().showMessage("InkIt: no drawings to jump to", 3000)
                return
            cur = int(self.canvas.current_frame)
            target = None
            if direction > 0:
                for f in frames:
                    if f > cur:
                        target = f
                        break
                if target is None:
                    target = frames[0]
            else:
                for f in reversed(frames):
                    if f < cur:
                        target = f
                        break
                if target is None:
                    target = frames[-1]
            if target is not None and target != cur:
                self._show_frame(target)
                self.statusBar().showMessage(f"InkIt drawing: frame {target}", 3000)
            else:
                self.statusBar().showMessage("InkIt: already at the drawing edge", 3000)
        except Exception as e:
            self.statusBar().showMessage(f"InkIt drawing nav error: {e}", 4000)

    def _read_maya_socket(self, sock) -> None:
        try:
            data = bytes(sock.readAll()).decode(errors="ignore")
        except Exception:
            return
        for line in data.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.upper().startswith("FRAME"):
                parts = line.split()
                if len(parts) >= 2:
                    try:
                        f = int(float(parts[1]))
                        self._apply_maya_frame(f)
                    except Exception:
                        pass
            elif line.upper().startswith("OFFSET"):
                parts = line.split()
                if len(parts) >= 2:
                    try:
                        self._set_maya_offset(int(float(parts[1])), save=True)
                    except Exception:
                        pass
            elif line.upper().startswith("SYNC"):
                parts = line.split()
                if len(parts) >= 2:
                    try:
                        on = bool(int(float(parts[1])))
                        self._maya_sync_guard = True
                        try:
                            self._settings["maya_sync"] = on
                            self._update_maya_status_indicator()
                        finally:
                            self._maya_sync_guard = False
                    except Exception:
                        pass
            elif line.upper().startswith("CURFRAME"):
                # Maya's InkIt Sync window asked for the app's current frame.
                self._send_inkit_frame_to_maya()
            elif line.upper().startswith("NEXTDRAW"):
                self._goto_drawing(1)
            elif line.upper().startswith("PREVDRAW"):
                self._goto_drawing(-1)
            elif line.upper() == "PLAY":
                self._maya_sync_guard = True
                try:
                    if not self.playing:
                        self.playing = True
                        self.btn_play.setIcon(self._play_icon(True))
                        # in sync mode, don't start local timer — Maya drives frames
                        if not bool(self._settings.get("maya_sync", False)):
                            interval = max(8, int(1000 / max(self.project.fps, 1)))
                            self.play_timer.start(interval)
                            if self._player is not None and self.audio_on and not getattr(self.canvas, "is_board", False):
                                self._sync_audio()
                                self._player.play()
                finally:
                    self._maya_sync_guard = False
            elif line.upper() == "PAUSE":
                self._maya_sync_guard = True
                try:
                    if self.playing:
                        self.playing = False
                        self.play_timer.stop()
                        self.btn_play.setIcon(self._play_icon(False))
                        if self._player is not None:
                            self._player.pause()
                finally:
                    self._maya_sync_guard = False

    def _send_inkit_frame_to_maya(self) -> None:
        """Maya's InkIt Sync window asked for the app's current frame."""
        try:
            f = self.project.display_frame(int(self.canvas.current_frame))
        except Exception:
            return
        self._send_maya_message(f"INKITFRAME {f}")  # displayed number (first frame = 1)

    def _apply_maya_frame(self, maya_frame: int) -> None:
        if not bool(self._settings.get("maya_sync", False)):
            return
        if self.project.frame_count <= 0:
            return
        # Maya frame M -> InkIt frame number N = M - offset -> 0-based index N - 1
        inkit = int(maya_frame) - int(self._maya_offset) - FIRST_FRAME
        inkit = max(0, min(inkit, int(self.project.frame_count) - 1))
        # coalesce — Maya may send 60fps during drag/play, process at display rate
        self._maya_pending_frame = inkit
        if not self._maya_sync_timer.isActive():
            self._maya_sync_timer.start()

    def _process_maya_pending(self) -> None:
        if self._maya_pending_frame is None:
            self._maya_sync_timer.stop()
            return
        inkit = self._maya_pending_frame
        self._maya_pending_frame = None
        if inkit == int(self.canvas.current_frame):
            if self._maya_pending_frame is None:
                self._maya_sync_timer.stop()
            return
        self._maya_sync_guard = True
        try:
            if self.reader.cap is None and not getattr(self.canvas, "is_board", False) and not self._is_still:
                self.canvas.current_frame = inkit
                try:
                    self.slider.blockSignals(True)
                    self.slider.setValue(inkit)
                finally:
                    self.slider.blockSignals(False)
                self._update_time_label()
                self.canvas.update()
            else:
                self._show_frame(inkit)
        finally:
            self._maya_sync_guard = False
            if self._maya_pending_frame is None:
                self._maya_sync_timer.stop()
            self._update_maya_status_indicator()

    def _set_maya_offset(self, offset: int, save: bool = True) -> None:
        self._maya_offset = int(offset)
        self._settings["maya_offset"] = int(offset)
        # per-shot remember
        try:
            if getattr(self.project, "path", None):
                self._maya_offsets[str(self.project.path)] = int(offset)
                self._settings["maya_offsets"] = dict(self._maya_offsets)
        except Exception:
            pass
        if save:
            self._schedule_save()
        self._update_maya_status_indicator()
        cur = self.project.display_frame(self.canvas.current_frame)
        self.statusBar().showMessage(f"Maya offset: {offset}  (InkIt {cur} = Maya {cur + int(offset)})", 4000)

    def _prompt_maya_offset(self) -> None:
        cur = int(self._maya_offset)
        start = FIRST_FRAME
        disp = self.project.display_frame(self.canvas.current_frame)
        hint = (f"Which Maya frame should equal InkIt frame {start} (the clip's first frame)?\n"
                f"Current: Maya {cur + start} = InkIt {start}  (InkIt {disp} is Maya {cur + disp})")
        val, ok = QInputDialog.getInt(self, "Maya Start Frame", hint, cur + start, -1000000, 10000000, 1)
        if ok:
            self._set_maya_offset(int(val) - start, save=True)
            if self._maya_server is not None:
                self.statusBar().showMessage(f"Maya Sync ON  (port {self._maya_port}  offset {self._maya_offset})", 3000)

    def _migrate_maya_offsets(self) -> None:
        """One-time move of saved Maya offsets to 1-based InkIt frame numbers.

        Old builds stored  Maya = index + offset  (InkIt counted from 0, or from
        a user start frame S:  Maya = index + S + offset). Now  Maya = index + 1
        + offset, so each saved offset becomes  old + S - 1  to keep the exact
        same Maya frame for every clip frame. The old hard-coded default 10045
        was never user-configured: it becomes 0 (InkIt 1 = Maya 1).
        """
        st = self._settings
        if int(st.get("maya_offset_base", 0) or 0) == FIRST_FRAME:
            return
        starts_by_key = dict(st.get("start_frames", {}) or {})

        def start_for(path: str) -> int:
            try:
                key = str(Path(path).resolve()).lower()
            except Exception:
                key = str(path).lower()
            return int(starts_by_key.get(key, 0) or 0)

        if "maya_offset" in st:
            old = int(st.get("maya_offset") or 0)
            st["maya_offset"] = 0 if old in (0, 10045) else old - FIRST_FRAME
        st["maya_offsets"] = {
            p: int(v) + start_for(p) - FIRST_FRAME for p, v in (st.get("maya_offsets", {}) or {}).items()
        }
        st.pop("start_frames", None)  # start numbers are gone: first frame is always 1
        st["maya_offset_base"] = FIRST_FRAME

    def _load_maya_offset_for_path(self, path: str | None) -> None:
        if not path:
            return
        off = self._maya_offsets.get(str(path))
        if off is not None:
            self._maya_offset = int(off)

    def _maybe_send_to_maya(self, inkit_frame: int) -> None:
        if not bool(self._settings.get("maya_sync", False)):
            return
        if getattr(self, "_maya_sync_guard", False):
            return
        if time.time() < getattr(self, "_maya_send_fail_until", 0):
            return
        try:
            import socket
            # InkIt frame number N (index + 1) -> Maya frame N + offset
            maya_frame = self.project.display_frame(inkit_frame) + int(self._maya_offset)
            s = socket.socket()
            s.settimeout(0.015)
            s.connect(("127.0.0.1", int(self._maya_send_port)))
            s.sendall(f"FRAME {maya_frame}\n".encode())
            s.close()
        except Exception:
            self._maya_send_fail_until = time.time() + 1.0
            pass

    def _push_app_frame(self, inkit_frame: int) -> None:
        if not bool(self._settings.get("maya_sync", False)):
            return
        if time.time() < getattr(self, "_maya_send_fail_until", 0):
            return
        try:
            import socket
            s = socket.socket()
            s.settimeout(0.015)
            s.connect(("127.0.0.1", int(self._maya_send_port)))
            s.sendall(f"APPFRAME {self.project.display_frame(inkit_frame)}\n".encode())
            s.close()
        except Exception:
            self._maya_send_fail_until = time.time() + 1.0
            pass

    def _toggle_loop(self) -> None:
        # Button clicks already flip check state; shortcuts do not.
        if self.sender() is self.btn_loop:
            self.loop = self.btn_loop.isChecked()
        else:
            self.loop = not self.loop
            self.btn_loop.setChecked(self.loop)
        self.btn_loop.setIcon(make_tool_icon("loop", self.loop))
        self.btn_loop.setToolTip("Loop on" if self.loop else "Loop off")
        self._settings["loop"] = self.loop
        self._schedule_save()

    def _scrub(self, v: int) -> None:
        if self.playing:
            self.playing = False
            self.play_timer.stop()
            self.btn_play.setIcon(self._play_icon(False))
            if self._player is not None:
                self._player.pause()
        self._show_timeline_index(v)

    def _step(self, d: int) -> None:
        self._show_timeline_index(self._tl_index + d)

    def _audio_clock(self) -> bool:
        if not self.audio_on or self._player is None:
            return False
        try:
            from PySide6.QtMultimedia import QMediaPlayer as QMP
            return self._player.playbackState() == QMP.PlaybackState.PlayingState
        except Exception:
            return False

    def _play_icon(self, playing: bool) -> QIcon:
        """Play/Pause glyph — reskinnable via icons/play.png or icons/pause.png."""
        f = ICONS_DIR / ("pause.png" if playing else "play.png")
        if f.is_file():
            return QIcon(str(f))
        return make_tool_icon("pause" if playing else "play")

    def _toggle_play(self) -> None:
        # Maya sync: play/pause is driven by active window — if Maya is reachable, delegate
        if bool(self._settings.get("maya_sync", False)) and not getattr(self, "_maya_sync_guard", False):
            if self._is_maya_reachable():
                will_play = not self.playing
                self._send_maya_message("PLAY" if will_play else "PAUSE")
                self.playing = will_play
                self.btn_play.setIcon(self._play_icon(will_play))
                if will_play:
                    self.play_timer.stop()
                    if self._player is not None:
                        try: self._player.pause()
                        except: pass
                else:
                    self.play_timer.stop()
                    if self._player is not None:
                        try: self._player.pause()
                        except: pass
                return
            # Maya not running — fall through to local playback
        is_board = bool(getattr(self.canvas, "is_board", False))
        can_play = (not is_board and self.reader.cap is not None) or (
            is_board and self.project.frame_count > 1
        )
        if not can_play:
            return
        self.playing = not self.playing
        if self.playing:
            interval = max(8, int(1000 / max(self.project.fps, 1)))
            self.play_timer.start(interval)
            self.btn_play.setIcon(self._play_icon(True))
            if self._player is not None and self.audio_on and not is_board:
                self._sync_audio()
                self._player.play()
        else:
            self.play_timer.stop()
            self.btn_play.setIcon(self._play_icon(False))
            if self._player is not None:
                self._player.pause()

    def _tick(self) -> None:
        trimmed = self.project.is_trimmed()
        tot = self.project.timeline_length()
        if not trimmed and self._audio_clock():
            fps = max(self.project.fps, 0.001)
            frame = int(self._player.position() * fps / 1000.0)
            last = max(self.project.frame_count - 1, 0)
            try:
                from PySide6.QtMultimedia import QMediaPlayer as _QMP
                pos = int(self._player.position())
                dur = int(self._player.duration())
                at_end = self._player.mediaStatus() == _QMP.MediaStatus.EndOfMedia or (
                    dur > 0 and pos >= dur - 40
                )
            except Exception:
                at_end = False
            if frame > last or at_end:
                if self.loop:
                    self._player.setPosition(0)
                    self._show_timeline_index(0)
                else:
                    self.playing = False
                    self.play_timer.stop()
                    self.btn_play.setIcon(self._play_icon(False))
                    self._player.pause()
                return
            if frame != self.canvas.current_frame:
                self._show_timeline_index(frame)
            return
        nxt = self._tl_index + 1
        if nxt >= tot:
            if self.loop and tot > 0:
                self._show_timeline_index(0)
                if not trimmed and self.audio_on and self._player is not None:
                    self._player.setPosition(0)
                    self._player.play()
            else:
                self.playing = False
                self.play_timer.stop()
                self.btn_play.setIcon(self._play_icon(False))
                if self._player is not None:
                    self._player.pause()
            return
        self._show_timeline_index(nxt)

    def export_video(self) -> None:
        if not self.project.path and not getattr(self.canvas, "is_board", False):
            QMessageBox.information(self, "Export", "Open a video first.")
            return
        if self._is_still:
            self._export_still_image()
            return
        ffmpeg_bin = get_ffmpeg_path()
        if not (Path(ffmpeg_bin).is_file() or shutil.which(ffmpeg_bin)):
            QMessageBox.critical(self, "Export", "FFmpeg was not found. Install FFmpeg and try again.")
            return
        export_dir = self._settings.get("last_export_dir") or self._save_start_dir()
        default = str(Path(export_dir or Path(self.project.path).parent) / (media_stem(self.project.path) + "_notes.mp4"))
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Export video with notes",
            default,
            "MP4 (*.mp4);;QuickTime MOV (*.mov)",
        )
        if not path:
            return
        # Finalize any in-progress stroke so it's in the project
        self.canvas._end()
        # Snapshot strokes for the worker to avoid cross-thread dict access
        strokes_snapshot = {f: list(strokes) for f, strokes in self.project.strokes.items()}
        overlay_snapshot = list(self.project.overlay_strokes)
        self._progress = QProgressDialog("Exporting…", "Hide", 0, 100, self)
        self._progress.setWindowModality(Qt.WindowModality.WindowModal)
        self._progress.setMinimumDuration(0)
        trim_cuts = self.project._clamped_cuts() if self.project.is_trimmed() else None
        self._worker = ExportWorker(
            self.project.path, self.project, path,
            export_audio=self.export_audio, antialias=bool(self.canvas.antialias),
            strokes_snapshot=strokes_snapshot,
            overlay_snapshot=overlay_snapshot,
            clip_opacity=float(getattr(self.canvas, "clip_opacity", 1.0)),
            fade_color=str(getattr(self.canvas, "fade_color", QColor("#ffffff")).name(QColor.NameFormat.HexRgb)) if hasattr(getattr(self.canvas, "fade_color", None), "name") else str(getattr(self.canvas, "fade_color", "#ffffff")),
            notes_opacity=float(getattr(self.canvas, "notes_opacity", 1.0)),
            cuts=trim_cuts,
        )
        self._worker.progress.connect(self._progress.setValue)
        self._worker.failed.connect(self._export_fail)
        self._worker.finished_ok.connect(self._export_ok)
        self._worker.start()

    def _export_still_image(self) -> None:
        """Exports the annotated image (strokes baked in) as PNG/JPG."""
        export_dir = self._settings.get("last_export_dir") or self._save_start_dir()
        default = str(Path(export_dir or Path(self.project.path).parent) / (media_stem(self.project.path) + "_notes.png"))
        path, _ = QFileDialog.getSaveFileName(
            self, "Export image with notes", default,
            "PNG (*.png);;JPEG (*.jpg);;BMP (*.bmp)"
        )
        if not path:
            return
        if not Path(path).suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp"):
            path += ".png"
        # Apply clip opacity vs fade_color to still image background before notes (like Canvas paintEvent)
        base = self._still_bgr.copy() if self._still_bgr is not None else np.zeros((1080, 1920, 3), dtype=np.uint8)
        clip_op = float(getattr(self.canvas, "clip_opacity", 1.0))
        if clip_op < 0.995 and base is not None:
            fc = getattr(self.canvas, "fade_color", QColor("#ffffff"))
            fade_hex = fc.name(QColor.NameFormat.HexRgb) if hasattr(fc, "name") else str(fc)
            c = QColor(fade_hex)
            fade_bgr = np.array([c.blue(), c.green(), c.red()], dtype=np.float32)
            base = (base.astype(np.float32) * clip_op + fade_bgr * (1.0 - clip_op)).astype(np.uint8)
        # Ensure pending stroke finalized
        self.canvas._end()
        out = render_annotations_on_bgr(
            base, self.project.strokes.get(0, []),
            antialias=bool(self.canvas.antialias),
            notes_opacity=float(getattr(self.canvas, "notes_opacity", 1.0)),
        )
        if self.project.overlay_strokes:
            out = render_annotations_on_bgr(
                out, self.project.overlay_strokes,
                antialias=bool(self.canvas.antialias),
                notes_opacity=float(getattr(self.canvas, "notes_opacity", 1.0)),
            )
        ok = cv2.imwrite(path, out)
        if not ok:
            QMessageBox.critical(self, "Export failed", f"Could not write:\n{path}")
            return
        self._settings["last_export_dir"] = str(Path(path).parent)
        self._schedule_save()
        QMessageBox.information(self, "Export", f"Saved:\n{path}")

    def _export_fail(self, msg: str) -> None:
        self._progress.close()
        QMessageBox.critical(self, "Export failed", msg)

    def _export_ok(self, dest: str) -> None:
        self._progress.close()
        self._settings["last_export_dir"] = str(Path(dest).parent)
        self._schedule_save()
        QMessageBox.information(self, "Export", f"Saved:\n{dest}")

    def _settings_path(self) -> Path:
        return config_dir() / "settings.json"

    def _load_app_settings(self) -> None:
        path = self._settings_path()
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        if isinstance(data, dict):
            self._settings.update(data)
        # Live sync never resumes from the previous session — always start OFF.
        self._settings["maya_sync"] = False
        self.time_mode = self._settings.get("time_mode", "frames")
        self.loop = bool(self._settings.get("loop", True))
        self.audio_on = bool(self._settings.get("audio", True))
        self.audio_volume = min(max(int(self._settings.get("volume", 100)), 0), 100)
        self.export_audio = bool(self._settings.get("export_audio", True))

    def _schedule_save(self) -> None:
        if getattr(self, "_loading_settings", False):
            return
        self._persist_timer.start(400)

    def _snapshot_tools(self) -> None:
        if not hasattr(self, "btn_tool"):
            return
        self._settings["color"] = self.canvas.color.name(QColor.NameFormat.HexRgb)
        self._settings["brush"] = int(self._tool_sizes["pen"])
        self._settings["brush_eraser"] = int(self._tool_sizes["eraser"])
        self._settings["pen_opacity"] = int(self.sl_pen_op.value())
        self._settings["clip_opacity"] = int(self.sl_clip_op.value())
        self._settings["notes_opacity"] = int(self.sl_notes_op.value())
        self._settings["notes_visible"] = bool(self.btn_hide.isChecked())
        self._settings["tool"] = self.canvas.tool
        self._settings["hardness"] = int(self.sl_hard.value())
        self._settings["lazy_mouse"] = int(self.sl_lazy.value())
        self._settings["pen_antialias"] = bool(self.canvas.antialias)
        self._settings["cursor_mode"] = self.canvas.cursor_mode
        self._settings["cursor_custom"] = self.canvas.cursor_custom
        self._settings["cursor_color"] = self.canvas.cursor_color.name(QColor.NameFormat.HexRgb)
        self._settings["cursor_width"] = int(self.canvas.cursor_width)
        self._settings["cursor_dot"] = bool(self.canvas.cursor_dot)
        self._settings["pen_pressure_curve"] = [
            list(q) for q in getattr(self.canvas, "pressure_curve", DEFAULT_PRESSURE_CURVE)
        ]
        self._settings["board_bg"] = self.canvas.board_bg.name(QColor.NameFormat.HexRgb)
        self._settings["onion"] = bool(getattr(self.canvas, "onion_enabled", False))
        self._settings["onion_depth_prev"] = int(getattr(self.canvas, "onion_depth_prev", 1))
        self._settings["onion_depth_next"] = int(getattr(self.canvas, "onion_depth_next", 1))
        self._settings["onion_opacity"] = int(round(float(getattr(self.canvas, "onion_opacity", 0.35)) * 100))
        self._settings["onion_prev"] = self.canvas.onion_prev.name(QColor.NameFormat.HexRgb)
        self._settings["onion_next"] = self.canvas.onion_next.name(QColor.NameFormat.HexRgb)
        self._settings["loop"] = bool(self.loop)
        self._settings["audio"] = bool(self.audio_on)
        self._settings["export_audio"] = bool(self.export_audio)
        self._settings["time_mode"] = self.time_mode
        self._settings["queue_visible"] = bool(getattr(self, "queue_visible", True))
        self._settings["queue_minimized"] = bool(getattr(self, "queue_minimized", False))
        side = getattr(self, "queue_side", "left")
        self._settings["queue_side"] = side if side in ("left", "right") else "left"

    def _write_app_settings(self) -> None:
        self._snapshot_tools()
        try:
            data = dict(self._settings)
            # Sync state is session-only: the saved file always says OFF so the
            # next launch opens with Maya sync disabled.
            data["maya_sync"] = False
            self._settings_path().write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _apply_settings_to_ui(self) -> None:
        self._loading_settings = True
        s = self._settings
        self._apply_color(QColor(s.get("color", "#ff3b30")))
        self._tool_sizes["pen"] = min(max(int(s.get("brush", 6)), 1), 80)
        self._tool_sizes["eraser"] = min(max(int(s.get("brush_eraser", 30)), 1), 80)
        self.btn_tool.setValue(self._tool_sizes[self.canvas.tool])
        self.sl_pen_op.setValue(int(s.get("pen_opacity", 100)))
        self.sl_clip_op.setValue(int(s.get("clip_opacity", 100)))
        self.sl_notes_op.setValue(int(s.get("notes_opacity", 100)))
        self.sl_hard.setValue(int(s.get("hardness", 100)))
        self.sl_lazy.setValue(int(s.get("lazy_mouse", 0)))
        self.canvas.lazy_strength = min(max(int(s.get("lazy_mouse", 0)), 0), 100) / 100.0
        self.canvas.antialias = bool(s.get("pen_antialias", True))
        self.canvas.board_bg = QColor(s.get("board_bg", "#ffffff"))
        self.canvas.onion_prev = QColor(s.get("onion_prev", "#c248ff"))
        self.canvas.onion_next = QColor(s.get("onion_next", "#33ccff"))
        if hasattr(self, "btn_onion"):
            self.btn_onion.setOn(bool(s.get("onion", False)))
        if hasattr(self, "spin_onion_prev"):
            self.spin_onion_prev.setValue(min(max(int(s.get("onion_depth_prev", 1)), 0), 5))
            self.spin_onion_next.setValue(min(max(int(s.get("onion_depth_next", 1)), 0), 5))
            self.canvas.onion_depth_prev = self.spin_onion_prev.value()
            self.canvas.onion_depth_next = self.spin_onion_next.value()
        if hasattr(self, "btn_onion"):
            v = min(max(int(s.get("onion_opacity", 35)), 5), 100)
            self.btn_onion.setValue(v)
            self.canvas.onion_opacity = v / 100.0
        curve = s.get("pen_pressure_curve")
        if not curve:
            # migrate the old gamma setting into an equivalent 5-point curve
            g = min(max(float(s.get("pen_pressure_gamma", 1.0)), 0.5), 2.0)
            curve = [[i / 4.0, (i / 4.0) ** g] for i in range(5)]
        self.canvas.pressure_curve = normalize_pressure_curve(curve)
        self.canvas.set_cursor_config(
            s.get("cursor_mode", "circle"),
            s.get("cursor_custom", ""),
            QColor(s.get("cursor_color", "#ffffff")),
            int(s.get("cursor_width", 2)),
            bool(s.get("cursor_dot", True)),
        )
        self.canvas.fade_color = QColor("#ffffff")
        vis = bool(s.get("notes_visible", True))
        self.btn_hide.setChecked(vis)
        self.canvas.notes_visible = vis
        self.btn_hide.setIcon(make_tool_icon("eye", vis))
        self._set_tool(s.get("tool", "pen") if s.get("tool") in ("pen", "eraser") else "pen")
        self.canvas.overlay_draw = bool(s.get("overlay_draw", False))
        self.btn_overlay.setChecked(self.canvas.overlay_draw)
        self.loop = bool(s.get("loop", True))
        self.btn_loop.setChecked(self.loop)
        self.btn_loop.setIcon(make_tool_icon("loop", self.loop))
        self.audio_on = bool(s.get("audio", True))
        self.audio_volume = min(max(int(s.get("volume", 100)), 0), 100)
        self.export_audio = bool(s.get("export_audio", True))
        self.btn_audio.setChecked(self.audio_on)
        self.btn_audio.setVolumeLevel(self.audio_volume)
        self._update_audio_icon()
        self.btn_audio.setToolTip(
            f"Audio {'on' if self.audio_on else 'off'} — drag to set volume ({self.audio_volume}%)"
        )
        self.time_mode = s.get("time_mode", "frames")
        self._theme_name = "dark"  # Light mode disabled for now
        self.canvas.frame_overlay = bool(s.get("frame_overlay", False))
        self._update_time_label()
        self._apply_audio_mute()
        self._refresh_color_swatches()
        self._loading_settings = False

    def _push_recent(self, key: str, path: str) -> None:
        items = [p for p in self._settings.get(key, []) if isinstance(p, str) and p != path]
        items.insert(0, path)
        self._settings[key] = items[:10]
        self._rebuild_recent_menus()
        self._write_app_settings()

    def _rebuild_recent_menus(self) -> None:
        if not hasattr(self, "_recent_open_menu"):
            return
        for menu, key, opener in (
            (self._recent_open_menu, "recent_open", self._open_recent_open),
            (self._recent_saved_menu, "recent_saved", self._open_recent_saved),
        ):
            menu.clear()
            items = [p for p in self._settings.get(key, []) if isinstance(p, str)]
            if not items:
                empty = QAction("(empty)", self)
                empty.setEnabled(False)
                menu.addAction(empty)
                continue
            for p in items:
                act = QAction(p, self)
                act.triggered.connect(lambda _=False, path=p, fn=opener: fn(path))
                menu.addAction(act)

    def _open_recent_open(self, path: str) -> None:
        if not media_exists(path):
            QMessageBox.warning(self, "Recent", f"File not found:\n{path}")
            items = [p for p in self._settings.get("recent_open", []) if p != path]
            self._settings["recent_open"] = items
            self._rebuild_recent_menus()
            self._write_app_settings()
            return
        if path.lower().endswith((".json", ".inkit")):
            self._open_scene_path(path)
        elif _is_image_path(path):
            self._open_image_path(path)
        else:
            self._open_video_path(path)

    def _open_recent_saved(self, path: str) -> None:
        if not Path(path).is_file():
            QMessageBox.warning(self, "Recent", f"File not found:\n{path}")
            items = [p for p in self._settings.get("recent_saved", []) if p != path]
            self._settings["recent_saved"] = items
            self._rebuild_recent_menus()
            self._write_app_settings()
            return
        self._open_scene_path(path)

    def _open_scene_path(self, path: str) -> None:
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception as e:
            QMessageBox.critical(self, "Open scene", str(e))
            return
        proj = Project()
        proj.load_json(data, scene_dir=Path(path).parent)
        proj.scene_path = path
        video = proj.path
        if not video and proj.frame_count > 0:
            # Media-less drawing board scene
            if self._bind_board_data(proj, path):
                self._settings["last_open_dir"] = str(Path(path).parent)
            return
        if not video or not media_exists(video):
            QMessageBox.warning(self, "Open scene", "Scene loaded, but the clip was not found. Choose the media file.")
            video, _ = QFileDialog.getOpenFileName(
                self, "Locate clip for this scene", self._open_start_dir(),
                "Media (*.mp4 *.mov *.MP4 *.MOV *.png *.jpg *.jpeg *.bmp *.webp);;All files (*.*)"
            )
            if not video:
                return
            proj.path = video
        if _is_image_path(proj.path):
            ok = self._open_image_path(proj.path, strokes=proj.strokes)
        else:
            ok = self._open_video_path(proj.path, strokes=proj.strokes)
        if ok:
            self.project.text_notes = list(proj.text_notes)
            self.project.trim_cuts = list(getattr(proj, "trim_cuts", []))
            self.project.draft_cuts = list(getattr(proj, "draft_cuts", self.project.trim_cuts))
            if proj.fps_override:
                self._apply_fps(float(proj.fps_override), remember=False)
            self._tl_index = 0
            self._sync_trim_bar_bounds(sync_draft=False)
            if self.project.is_trimmed():
                self._show_timeline_index(0)
            self._refresh_marks()
            self.project.scene_path = path
            self.project.user_saved = not is_autosave_name(path)
            self._settings["last_open_dir"] = str(Path(path).parent)
            self._push_recent("recent_open", path)
            self._refresh_marks()
            self.setWindowTitle(f"{title_base()} — {Path(proj.path).name}  [{Path(path).name}]")

    # -----------------------------------------------------------------------
    # Audio Engine & Playback Synchronization
    # -----------------------------------------------------------------------

    def _init_audio_engine(self) -> None:
        """Initializes QtMultimedia QMediaPlayer and QAudioOutput for audio playback."""
        try:
            from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
        except Exception:
            return
        self._QMediaPlayer = QMediaPlayer
        self._audio_out = QAudioOutput()
        self._player = QMediaPlayer()
        self._player.setAudioOutput(self._audio_out)
        self._apply_audio_mute()
        self._player.mediaStatusChanged.connect(self._audio_status_changed)

    def _apply_audio_mute(self) -> None:
        if self._audio_out is not None:
            self._audio_out.setMuted(not self.audio_on)
            vol = min(max(int(self.audio_volume), 0), 100) / 100.0
            self._audio_out.setVolume(vol)

    def eventFilter(self, obj, ev) -> bool:
        """Horizontal drag on the audio button adjusts volume (click still toggles)."""
        # Hover anywhere: show the widget's statusTip — falling back to its
        # tooltip / nearest ancestor tooltip — in the status bar, then clear on
        # leave. Floating tooltip windows are suppressed entirely (QEvent.ToolTip
        # is consumed), so ALL hover info lives in the status bar only.
        et = ev.type()
        if obj is getattr(self, "notes_list", None) and et == QEvent.Type.KeyPress and ev.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            it = self.notes_list.currentItem()
            if it is not None:
                self._delete_text_note(int(it.data(Qt.ItemDataRole.UserRole)))
            return True
        if et == QEvent.Type.ToolTip:
            return True  # no floating tooltips — hover info goes to the status bar
        # Eyedropper owns ALL mouse input while open: clicks sample the color
        # under the cursor and are never delivered to buttons underneath.
        pk = getattr(self, "_screen_picker", None)
        if pk is not None and et in (
            QEvent.Type.MouseButtonPress,
            QEvent.Type.MouseButtonRelease,
            QEvent.Type.MouseButtonDblClick,
            QEvent.Type.MouseMove,
            QEvent.Type.Wheel,
            QEvent.Type.TabletPress,
            QEvent.Type.TabletRelease,
            QEvent.Type.KeyPress,
        ):
            if et == QEvent.Type.KeyPress and ev.key() == Qt.Key.Key_Escape:
                pk.cancel()
            elif et == QEvent.Type.MouseButtonPress:
                if ev.button() == Qt.MouseButton.LeftButton:
                    pk.pick_global()
                elif ev.button() == Qt.MouseButton.RightButton:
                    pk.cancel()
            return True  # swallow — nothing else reacts while picking
        # Right-click shot list background (not the list rows, which have their
        # own menu): move the panel between sides
        qp = getattr(self, "queue_panel", None)
        ql = getattr(self, "queue_list", None)
        if (
            et == QEvent.Type.ContextMenu
            and qp is not None
            and obj is not ql
            and (obj is qp or (isinstance(obj, QWidget) and qp.isAncestorOf(obj)))
        ):
            self._queue_panel_context_menu(ev)
            return True
        if et == QEvent.Type.Enter and obj is not self:
            vis = getattr(obj, "isVisible", None)
            if callable(vis) and not vis():
                return super().eventFilter(obj, ev)  # off-screen: no hover info
            st = getattr(obj, "statusTip", None)
            tip = st() if callable(st) else ""
            if not tip:
                tt = getattr(obj, "toolTip", None)
                tip = (tt() or "").strip() if callable(tt) else ""
                if not tip:
                    par = obj
                    while True:
                        nxt = getattr(par, "parentWidget", None)
                        if not callable(nxt):
                            break
                        par = nxt()
                        if par is None or par is self:
                            break
                        t2 = (par.toolTip() or "").strip() if hasattr(par, "toolTip") else ""
                        if t2:
                            tip = t2
                            break
            tip = " ".join((tip or "").split())
            if tip:
                self.statusBar().showMessage(tip)
                self._hover_status = True
        elif et == QEvent.Type.Leave and getattr(self, "_hover_status", False):
            self.statusBar().clearMessage()
            self._hover_status = False
        lm = getattr(self, "lbl_meta", None)
        if hasattr(self, "btn_audio") and obj is self.btn_audio:
            t = ev.type()
            if t == QEvent.Type.MouseButtonPress and ev.button() == Qt.MouseButton.LeftButton:
                self._vol_drag_x = ev.position().x()
                self._vol_drag_start = int(self.audio_volume)
                self._vol_dragged = False
            elif t == QEvent.Type.MouseMove and self._vol_drag_x is not None:
                dx = ev.position().x() - self._vol_drag_x
                if not self._vol_dragged and abs(dx) > 3:
                    self._vol_dragged = True
                    if not self.audio_on:
                        self.btn_audio.setChecked(True)
                        self._toggle_audio()
                if self._vol_dragged:
                    vol = int(round(self._vol_drag_start + dx * 0.7))
                    vol = min(max(vol, 0), 100)
                    if vol != int(self.audio_volume):
                        self.audio_volume = vol
                        self.btn_audio.setVolumeLevel(vol)
                        self._update_audio_icon()
                        self._apply_audio_mute()
                        self.statusBar().showMessage(f"Volume {vol}%")
                        self.btn_audio.setToolTip(f"Audio on — drag to set volume ({vol}%)")
                    return True
            elif t == QEvent.Type.MouseButtonRelease and self._vol_dragged:
                self._vol_drag_x = None
                self._settings["volume"] = int(self.audio_volume)
                self._schedule_save()
                return True  # swallow release so click-toggle doesn't fire after a drag
            elif t in (QEvent.Type.Leave, QEvent.Type.MouseButtonRelease):
                self._vol_drag_x = None
        return super().eventFilter(obj, ev)

    def _update_audio_icon(self) -> None:
        """Shows the muted icon when audio is off OR volume is dragged to 0%."""
        audible = bool(self.audio_on) and int(self.audio_volume) > 0
        self.btn_audio.setIcon(make_tool_icon("audio", audible))

    def _load_clip_audio(self, path: str) -> None:
        if self._player is None:
            return
        self._player.stop()
        self._player.setSource(QUrl.fromLocalFile(path))
        self._apply_audio_mute()

    def _audio_status_changed(self, status) -> None:
        if self._player is None:
            return
        try:
            from PySide6.QtMultimedia import QMediaPlayer as QMP
            if status == QMP.MediaStatus.LoadedMedia or status == QMP.MediaStatus.BufferedMedia:
                if not self.playing:
                    self._sync_audio()
            if status == QMP.MediaStatus.EndOfMedia and self.playing:
                if self.loop:
                    self._player.setPosition(0)
                    self._player.play()
                    self._show_frame(0)
                else:
                    self.playing = False
                    self.play_timer.stop()
                    self.btn_play.setIcon(self._play_icon(False))
        except Exception:
            pass

    def _sync_audio(self) -> None:
        """Synchronizes audio track position with the active video frame index."""
        if self._player is None or not self.project.fps:
            return
        ms = int(round(self.canvas.current_frame / max(self.project.fps, 0.001) * 1000))
        self._player.setPosition(max(0, ms))

    def _toggle_audio(self) -> None:
        """Handler for Audio mute/unmute toggle button."""
        if self.sender() is self.btn_audio:
            self.audio_on = self.btn_audio.isChecked()
        else:
            self.audio_on = not self.audio_on
            self.btn_audio.setChecked(self.audio_on)
        self._update_audio_icon()
        self.btn_audio.setToolTip(
            f"Audio {'on' if self.audio_on else 'off'} — drag to set volume ({int(self.audio_volume)}%)"
        )
        self._apply_audio_mute()
        if self.playing and self.audio_on and self._player is not None:
            self._sync_audio()
            self._player.play()
        elif self._player is not None and not self.audio_on:
            self._player.pause()
        self._settings["audio"] = self.audio_on
        self._schedule_save()

    def _audio_context_menu(self, pos) -> None:
        """Context menu on right-click of the audio button to toggle audio export."""
        menu = QMenu(self)
        act = menu.addAction("Export audio")
        act.setCheckable(True)
        act.setChecked(self.export_audio)
        chosen = menu.exec(self.btn_audio.mapToGlobal(pos))
        if chosen is act:
            self.export_audio = act.isChecked()
            self._settings["export_audio"] = self.export_audio
            self._schedule_save()

    def _on_stroke_finished(self) -> None:
        self._refresh_marks()
        if hasattr(self, "_ovl_clear_action"):
            self._ovl_clear_action.setEnabled(bool(self.project is not None and self.project.overlay_strokes))
        self._autosave_timer.start(250)

    def _autosave_notes(self) -> None:
        """Saves automated scene backups to Documents/InkIt/Autosave."""
        if self.canvas._drawing:
            self._autosave_timer.start(400)
            return
        is_board = bool(getattr(self.canvas, "is_board", False)) and not self.project.path
        if not self.project.path and not is_board:
            return
        if not (
            self.project.annotated_frames()
            or self.project.text_notes
            or self.project.is_trimmed()
            or self.project.draft_cuts
            or self.project.user_saved
            or self.project.scene_path
        ):
            return
        if (
            self.project.user_saved
            and self.project.scene_path
            and Path(self.project.scene_path).parent.is_dir()
            and not is_autosave_name(self.project.scene_path)
        ):
            dest = Path(self.project.scene_path)
        else:
            stem = media_stem(self.project.path) if self.project.path else "board"
            dest = self.get_autosave_dir() / f"{stem}_autosave.inkit"
            if not self.project.user_saved:
                self.project.scene_path = str(dest)
        try:
            dest.write_text(json.dumps(self.project.to_json(), indent=2), encoding="utf-8")
            self._rebuild_autosave_menu()
            if dest.parent == self.get_autosave_dir():
                self._cleanup_autosaves()
            if self.project.user_saved and not is_autosave_name(dest):
                self.statusBar().showMessage(f"Saved {dest.name}", 2000)
            else:
                self.statusBar().showMessage(f"Autosaved {dest.name}", 2000)
        except Exception as e:
            self.statusBar().showMessage(f"Autosave failed: {e}", 4000)

    def closeEvent(self, ev) -> None:
        """Clean shutdown handler saving autosave notes and settings."""
        if getattr(self, "_pip_win", None) is not None:
            try:
                self._pip_win.hide()
            except Exception:
                pass
            self._pip_win = None
        self._settings["win_geometry"] = bytes(self.saveGeometry().toBase64()).decode("ascii")
        self._autosave_notes()
        self._write_app_settings()
        self.play_timer.stop()
        if self._player is not None:
            self._player.stop()
        self.reader.close()
        super().closeEvent(ev)


# ===========================================================================
# 10. SYSTEM INTEGRATION & ENTRY POINT
# ===========================================================================

def register_inkit_association() -> None:
    """Registers .inkit file type association with Windows Registry."""
    if "__compiled__" in globals():
        # Packaged (Nuitka onefile): the exe lives in a temp extraction dir,
        # so a Start Menu-style association would point at a volatile path.
        return
    try:
        import winreg
    except Exception:
        return
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        cmd = f'"{exe_path}" "%1"'
    else:
        pythonw = APP_DIR / ".venv" / "Scripts" / "pythonw.exe"
        if not pythonw.is_file():
            pythonw = Path(sys.executable).with_name("pythonw.exe")
        if not pythonw.is_file():
            return
        cmd = f'"{pythonw}" "{APP_DIR / "app.py"}" "%1"'
    icon = app_icon_path()
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\.inkit") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "InkIt.Document")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\InkIt.Document") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "InkIt scene")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\InkIt.Document\DefaultIcon") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, str(icon))
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\InkIt.Document\shell\open\command") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, cmd)
    except Exception:
        pass


def _resolve_open_behavior() -> str:
    """Reads the saved open-behavior setting (replace | queue | new_instance)."""
    try:
        data = json.loads((config_dir() / "settings.json").read_text(encoding="utf-8"))
        if isinstance(data, dict):
            b = str(data.get("open_behavior", "replace"))
            if b in ("replace", "queue", "new_instance"):
                return b
    except Exception:
        pass
    return "replace"


def _media_arg_paths() -> list[str]:
    """Command-line paths InkIt knows how to open (video, image, or scene)."""
    out: list[str] = []
    for arg in sys.argv[1:]:
        p = Path(arg)
        if p.is_file():
            low = p.suffix.lower()
            if low in (".inkit", ".json") or low in (".mp4", ".mov") or _is_image_path(p):
                out.append(str(p))
    return out


def _open_file_in_window(w: "MainWindow", path: str, behavior: str) -> None:
    """Opens `path` in MainWindow `w`, honoring the open-behavior setting.

    - "replace": clears the shot list, puts only this file in it, plays it.
    - "queue": adds the file to the shot list (deduped) and switch to it.
    - "new_instance": on a fresh window, stages the file in its own list and
      plays it.
    """
    p = Path(path)
    if not p.is_file():
        return
    if behavior == "replace":
        w._replace_queue([str(p)])
        return
    if behavior == "new_instance":
        w._set_queue([str(p)])
        return
    # queue: stage in the shot list and switch to it as the active clip
    keys = [str(Path(q).resolve()).lower() for q in w.queue_paths]
    key = str(p.resolve()).lower()
    if key in keys:
        idx = keys.index(key)
    else:
        w.queue_paths.append(path)
        w._queue_refresh()
        idx = len(w.queue_paths) - 1
    w._queue_open(idx)


def _apply_recv_payload(w: "MainWindow", payload: str, fallback_behavior: str = "replace") -> None:
    """Handles an IPC message from a second instance.

    `payload` is '<behavior>\\x00<path>\\x00<path>…' where <behavior> is the
    open behavior the sending instance resolved from the current settings.
    """
    tokens = [t for t in payload.split("\x00") if t.strip()]
    bhv = tokens[0] if tokens else fallback_behavior
    if bhv not in ("replace", "queue", "new_instance"):
        bhv = fallback_behavior
    paths = [t.strip() for t in tokens[1:]]
    if not paths:
        return
    if bhv == "replace":
        # Clear the primary window's list and play only the received file(s)
        w._replace_queue(paths)
        return
    if bhv == "new_instance":
        w._set_queue(paths)
        return
    for path in paths:
        _open_file_in_window(w, path, "queue")


def main() -> None:
    """Application main entry point."""
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("InkIt.App")
        except Exception:
            pass
    app = QApplication(sys.argv)
    app.setApplicationName("InkIt")
    app.setApplicationVersion(__version__)
    app.setStyle("Fusion")

    behavior = _resolve_open_behavior()
    arg_paths = _media_arg_paths()

    _GUARD = "InkIt-SingleInstance"
    _single = None
    _handled_externally = False
    try:
        from PySide6.QtNetwork import QLocalServer, QLocalSocket
        if behavior != "new_instance":
            # Single-window modes: hand the file(s) to the running instance if
            # one is up, otherwise this process becomes the primary instance.
            _probe = QLocalSocket()
            _probe.connectToServer(_GUARD)
            if _probe.waitForConnected(300):
                try:
                    # First token = the requested behavior, then the file paths
                    _probe.write((behavior + "\x00" + "\x00".join(arg_paths)).encode("utf-8"))
                    _probe.flush()
                    _probe.waitForBytesWritten(500)
                    _probe.disconnectFromServer()
                except Exception:
                    pass
                _probe.abort()
                _handled_externally = True
            else:
                _probe.abort()
                QLocalServer.removeServer(_GUARD)
                _single = QLocalServer()
                _single.listen(_GUARD)
        else:
            # Multi-window mode: never steal the guard from a running instance —
            # a second listener simply fails and this process runs on its own.
            _single = QLocalServer()
            try:
                _single.listen(_GUARD)
            except Exception:
                _single = None
    except Exception:
        _single = None

    if _handled_externally:
        # The file(s) went to the already-running window — this process must
        # not create a second, empty window.
        sys.exit(0)

    icon = app_icon_path()
    if not icon.is_file():
        try:
            target = (Path(sys.executable).parent if getattr(sys, "frozen", False) else APP_DIR) / "icon.png"
            write_default_icon(target)
            icon = target
        except Exception:
            pass
    if icon.is_file():
        app.setWindowIcon(QIcon(str(icon)))
    ensure_icon_assets()  # export reskinnable button PNGs to APP_DIR/icons
    register_inkit_association()
    w = MainWindow()
    if icon.is_file():
        w.setWindowIcon(QIcon(str(icon)))
    w.show()

    def _focus_existing() -> None:
        try:
            w.showNormal()
            w.raise_()
            w.activateWindow()
        except Exception:
            pass

    def _handle_connection() -> None:
        conn = _single.nextPendingConnection() if _single is not None else None
        if conn is not None:
            try:
                if conn.waitForReadyRead(1500):
                    payload = bytes(conn.readAll()).decode("utf-8", "replace")
                    _apply_recv_payload(w, payload, behavior)
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
        _focus_existing()

    if _single is not None:
        try:
            _single.newConnection.connect(_handle_connection)
        except Exception:
            pass

    # No startup board: the window opens on an empty "Drag your video or image
    # here" state until a file is opened or dropped.
    # Handle files passed via command-line arguments (e.g. double-clicking an
    # .inkit or video), unless a running instance already received them.
    if not _handled_externally:
        for path in arg_paths:
            _open_file_in_window(w, path, behavior)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
