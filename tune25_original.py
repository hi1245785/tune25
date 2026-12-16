#!/usr/bin/env python3
"""
LiteMusic - a tiny, ad-free music player for the music files on your computer.

Stack: Python + tkinter (the window) + pygame-ce (audio only) + mutagen (song info).
No browser engine, no background services, no ads, no internet needed.

Supported files: .mp3 .ogg .wav .flac

Shortcuts
  Space         play / pause
  Left / Right  back / forward 5 seconds
  Ctrl+Left/Right   previous / next track
  Ctrl+Up/Down  volume
  Ctrl+F        search
  Ctrl+L        add a song from a direct audio link
  Delete        remove selected tracks
  Enter         play selected track
"""
import colorsys
import json
import os
import queue
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

APP_NAME = "LiteMusic"
DATA_FILE = os.path.join(os.path.expanduser("~"), ".litemusic", "data.json")
DOWNLOAD_DIR = os.path.join(os.path.expanduser("~"), "Music", "LiteMusic")
AUDIO_EXT = (".mp3", ".ogg", ".wav", ".flac")
REPEAT_MODES = ("off", "all", "one")
MAX_DOWNLOAD = 500 * 1024 * 1024  # 500 MB per file
CT_EXT = {
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3",
    "audio/ogg": ".ogg", "application/ogg": ".ogg",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/wave": ".wav",
    "audio/flac": ".flac", "audio/x-flac": ".flac",
}

# colours
BG = "#121212"
PANEL = "#151515"
SIDE = "#0a0a0a"
BAR = "#0d0d0d"
FIELD = "#262626"
SEL = "#2e2e2e"
HOVER = "#202020"
NAV_SEL = "#12312d"
FG = "#f2f2f2"
MUTED = "#9a9a9a"
ACCENT = "#2dd4bf"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def fmt_time(sec):
    sec = int(max(0, sec))
    return "%d:%02d" % (sec // 60, sec % 60)


def shorten(text, limit):
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _clamp(value, lo, hi, default):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    if value != value:  # NaN
        return default
    return max(lo, min(hi, value))


def read_meta(path):
    """Title / artist / length of a song. Falls back to the file name."""
    title = os.path.splitext(os.path.basename(path))[0]
    artist = ""
    length = 0.0
    try:
        import mutagen

        f = mutagen.File(path, easy=True)
        if f is not None:
            info = getattr(f, "info", None)
            if info is not None:
                length = float(getattr(info, "length", 0) or 0)
            t = f.get("title")
            a = f.get("artist")
            if t and str(t[0]).strip():
                title = str(t[0]).strip()
            if a and str(a[0]).strip():
                artist = str(a[0]).strip()
    except Exception:
        pass
    return {"title": title, "artist": artist, "length": length}


def art_color(text):
    """A stable, pleasant dark colour for a song's cover tile."""
    h = 0
    for ch in str(text):
        h = (h * 31 + ord(ch)) & 0xFFFFFF
    r, g, b = colorsys.hsv_to_rgb((h % 360) / 360.0, 0.45, 0.55)
    return "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))


# --------------------------------------------------------------------------
# Downloading a direct link to an audio file
# --------------------------------------------------------------------------
class DownloadError(Exception):
    pass


def check_link(url):
    """Returns (True, cleaned_url) or (False, message for the user)."""
    url = (url or "").strip()
    low = url.lower()
    if "spotify.com" in low or low.startswith("spotify:"):
        return False, (
            "Spotify songs are copy-protected, so LiteMusic can't download them.\n\n"
            "Paste a direct link to an audio file instead (ending in .mp3, .ogg, .wav "
            "or .flac) from a site that allows downloads, such as Jamendo, "
            "the Internet Archive or Free Music Archive.")
    parts = urllib.parse.urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False, ("That doesn't look like a web link "
                       "(it should start with http:// or https://).")
    return True, url


def _filename_from(url, headers):
    name = ""
    cd = headers.get("Content-Disposition", "") or ""
    m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)\"?", cd, re.I)
    if m:
        name = urllib.parse.unquote(m.group(1))
    if not name:
        name = urllib.parse.unquote(os.path.basename(urllib.parse.urlparse(url).path))
    name = os.path.basename(name.replace("\\", "/"))
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name


def download_audio(url, dest_dir, on_progress=None, timeout=20):
    """Download one audio file into dest_dir. Returns the saved path."""
    ok, url = check_link(url)
    if not ok:
        raise DownloadError(url)
    req = urllib.request.Request(url, headers={"User-Agent": "LiteMusic/1.0"})
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        raise DownloadError("The site answered with error %s." % e.code)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise DownloadError("Couldn't reach that link (%s)." % getattr(e, "reason", e))

    with resp:
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype in ("text/html", "application/xhtml+xml"):
            raise DownloadError(
                "That link is a web page, not an audio file.\n"
                "Right-click the download button on the site and copy the link to the file "
                "itself (it usually ends in .mp3, .ogg, .wav or .flac).")
        stem, ext = os.path.splitext(_filename_from(url, resp.headers))
        ext = ext.lower()
        if ext not in AUDIO_EXT:
            ext = CT_EXT.get(ctype, "")
            if not ext:
                raise DownloadError("That file isn't mp3, ogg, wav or flac, "
                                    "so LiteMusic can't play it.")
        stem = stem.strip() or "download"
        try:
            total = int(resp.headers.get("Content-Length") or 0)
        except ValueError:
            total = 0
        if total > MAX_DOWNLOAD:
            raise DownloadError("That file is too big (limit 500 MB).")
        try:
            os.makedirs(dest_dir, exist_ok=True)
        except OSError as e:
            raise DownloadError("Couldn't create the folder %s (%s)." % (dest_dir, e))

        final = os.path.join(dest_dir, stem + ext)
        n = 2
        while os.path.exists(final):
            final = os.path.join(dest_dir, "%s (%d)%s" % (stem, n, ext))
            n += 1
        part = final + ".part"
        done = 0
        try:
            with open(part, "wb") as f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    done += len(chunk)
                    if done > MAX_DOWNLOAD:
                        raise DownloadError("That file is too big (limit 500 MB).")
                    f.write(chunk)
                    if on_progress:
                        on_progress(done, total)
            if done == 0:
                raise DownloadError("The link gave an empty file.")
            if total > 0 and done < total:
                raise DownloadError("Download failed: the connection was cut off. "
                                    "Please try again.")
            os.replace(part, final)
        except DownloadError:
            raise
        except Exception as e:
            raise DownloadError("Download failed (%s)." % e)
        finally:
            if os.path.exists(part):
                try:
                    os.remove(part)
                except OSError:
                    pass
    return final


# --------------------------------------------------------------------------
# Clock: keeps track of the play position (independent of pygame)
# --------------------------------------------------------------------------
class Clock:
    def __init__(self, now=time.monotonic):
        self.now = now
        self.base = 0.0
        self.t0 = 0.0
        self.running = False

    def start(self, pos=0.0):
        self.base = float(pos)
        self.t0 = self.now()
        self.running = True

    def pause(self):
        if self.running:
            self.base = self.position()
            self.running = False

    def resume(self):
        if not self.running:
            self.t0 = self.now()
            self.running = True

    def stop(self):
        self.base = 0.0
        self.running = False

    def position(self):
        if self.running:
            return self.base + (self.now() - self.t0)
        return self.base


# --------------------------------------------------------------------------
# Core: library, playlists, queue, saving. No window, no audio.
# --------------------------------------------------------------------------
class Core:
    def __init__(self, data_file=DATA_FILE, reader=read_meta):
        self.data_file = data_file
        self.reader = reader
        self.library = []      # list of file paths
        self.meta = {}         # path -> {"title", "artist", "length"}
        self.playlists = {}    # name -> list of paths
        self.volume = 0.8
        self.shuffle = False
        self.repeat = "off"
        self.queue = []        # paths in the order of the list they were started from
        self.order = []        # indexes into queue, in play order
        self.pos = -1          # position inside self.order
        self.load()

    # ---- saving / loading ------------------------------------------------
    def load(self):
        try:
            with open(self.data_file, encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                raise ValueError("not a dict")
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            # unreadable or corrupt: keep a copy so nothing is lost, start fresh
            try:
                os.replace(self.data_file, self.data_file + ".bad")
            except OSError:
                pass
            return

        lib = d.get("library", [])
        if isinstance(lib, list):
            self.library = list(dict.fromkeys(p for p in lib if isinstance(p, str)))

        meta = d.get("meta", {})
        if isinstance(meta, dict):
            for k, v in meta.items():
                if isinstance(k, str) and isinstance(v, dict):
                    self.meta[k] = {
                        "title": str(v.get("title", "")) or self._name(k),
                        "artist": str(v.get("artist", "")),
                        "length": _clamp(v.get("length", 0), 0, 10 ** 6, 0.0),
                    }

        pls = d.get("playlists", {})
        if isinstance(pls, dict):
            for name, items in pls.items():
                if isinstance(items, list):
                    self.playlists[str(name)] = list(
                        dict.fromkeys(p for p in items if isinstance(p, str))
                    )

        self.volume = _clamp(d.get("volume", 0.8), 0.0, 1.0, 0.8)
        self.shuffle = d.get("shuffle") is True
        rep = d.get("repeat", "off")
        self.repeat = rep if rep in REPEAT_MODES else "off"

    def save(self):
        data = {
            "library": self.library,
            "meta": self.meta,
            "playlists": self.playlists,
            "volume": self.volume,
            "shuffle": self.shuffle,
            "repeat": self.repeat,
        }
        try:
            os.makedirs(os.path.dirname(self.data_file) or ".", exist_ok=True)
            tmp = self.data_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self.data_file)
            return True
        except OSError:
            return False

    # ---- library ----------------------------------------------------------
    @staticmethod
    def _name(path):
        return os.path.splitext(os.path.basename(path))[0]

    def info(self, path):
        m = self.meta.get(path)
        if m:
            return m
        return {"title": self._name(path), "artist": "", "length": 0.0}

    @staticmethod
    def scan_folder(folder):
        found = []
        for root, dirs, files in os.walk(folder):
            dirs.sort(key=str.lower)
            for name in sorted(files, key=str.lower):
                if name.lower().endswith(AUDIO_EXT):
                    found.append(os.path.join(root, name))
        return found

    def add_paths(self, paths, progress=None):
        """Add songs to the library. Returns how many were new."""
        known = {os.path.normcase(p) for p in self.library}
        added = 0
        paths = list(paths)
        for i, p in enumerate(paths):
            p = os.path.abspath(p)
            key = os.path.normcase(p)
            if (
                not p.lower().endswith(AUDIO_EXT)
                or key in known
                or not os.path.isfile(p)
            ):
                continue
            self.library.append(p)
            known.add(key)
            self.meta[p] = self.reader(p)
            added += 1
            if progress and i % 25 == 0:
                progress(i + 1, len(paths))
        if added:
            self.save()
        return added

    def remove_from_library(self, paths):
        gone = set(paths)
        self.library = [p for p in self.library if p not in gone]
        for p in gone:
            self.meta.pop(p, None)
        for name in self.playlists:
            self.playlists[name] = [p for p in self.playlists[name] if p not in gone]
        self.save()

    # ---- playlists --------------------------------------------------------
    def create_playlist(self, name):
        name = (name or "").strip()
        if not name or name.lower() in {n.lower() for n in self.playlists} \
                or name.lower() == "library":
            return False
        self.playlists[name] = []
        self.save()
        return True

    def delete_playlist(self, name):
        if name in self.playlists:
            del self.playlists[name]
            self.save()

    def add_to_playlist(self, name, paths):
        if name not in self.playlists:
            return 0
        have = set(self.playlists[name])
        added = 0
        for p in paths:
            if p in self.meta and p not in have:
                self.playlists[name].append(p)
                have.add(p)
                added += 1
        if added:
            self.save()
        return added

    def remove_from_playlist(self, name, paths):
        if name in self.playlists:
            gone = set(paths)
            self.playlists[name] = [p for p in self.playlists[name] if p not in gone]
            self.save()

    def tracks_for(self, view, query=""):
        """view=None means the whole library, otherwise a playlist name."""
        src = self.library if view is None else self.playlists.get(view, [])
        q = (query or "").strip().lower()
        if not q:
            return list(src)
        out = []
        for p in src:
            m = self.info(p)
            hay = ("%s %s %s" % (m["title"], m["artist"], os.path.basename(p))).lower()
            if q in hay:
                out.append(p)
        return out

    # ---- queue ------------------------------------------------------------
    def start(self, paths, index):
        paths = list(paths)
        if not paths or not (0 <= index < len(paths)):
            self.queue, self.order, self.pos = [], [], -1
            return None
        self.queue = paths
        self._build_order(index)
        return self.current()

    def _build_order(self, first):
        idx = list(range(len(self.queue)))
        if self.shuffle:
            rest = [i for i in idx if i != first]
            random.shuffle(rest)
            self.order = [first] + rest
            self.pos = 0
        else:
            self.order = idx
            self.pos = first

    def current(self):
        if 0 <= self.pos < len(self.order):
            return self.queue[self.order[self.pos]]
        return None

    def toggle_shuffle(self):
        self.shuffle = not self.shuffle
        if self.order and self.pos >= 0:
            self._build_order(self.order[self.pos])
        self.save()
        return self.shuffle

    def cycle_repeat(self):
        self.repeat = REPEAT_MODES[(REPEAT_MODES.index(self.repeat) + 1) % len(REPEAT_MODES)]
        self.save()
        return self.repeat

    def _wrap(self):
        n = len(self.queue)
        last = self.order[self.pos]
        if self.shuffle:
            idx = list(range(n))
            random.shuffle(idx)
            if n > 1 and idx[0] == last:
                j = random.randrange(1, n)
                idx[0], idx[j] = idx[j], idx[0]
            self.order = idx
        self.pos = 0

    def advance(self, auto=False):
        """Next track. auto=True means the song ended by itself."""
        if not self.order:
            return None
        if auto and self.repeat == "one":
            return self.current()
        if self.pos + 1 < len(self.order):
            self.pos += 1
            return self.current()
        if auto and self.repeat != "all":
            return None  # end of the queue: stop
        self._wrap()
        return self.current()

    def previous(self):
        if not self.order:
            return None
        if self.pos > 0:
            self.pos -= 1
        elif self.repeat == "all":
            self.pos = len(self.order) - 1
        return self.current()


# --------------------------------------------------------------------------
# Audio: thin wrapper around pygame's music player (no window, no video)
# --------------------------------------------------------------------------
class Audio:
    def __init__(self):
        os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
        import pygame

        self.pg = pygame
        self.error = pygame.error
        pygame.mixer.init(frequency=44100, size=-16, channels=2, buffer=2048)

    def play(self, path, start=0.0):
        """Play from `start` seconds. Returns the position it really started at."""
        m = self.pg.mixer.music
        m.load(path)
        try:
            m.play(start=max(0.0, float(start)))
            return max(0.0, float(start))
        except self.pg.error:
            if start <= 0:
                raise
            m.play()  # this format can't jump: start from the beginning
            return 0.0

    def pause(self):
        self.pg.mixer.music.pause()

    def resume(self):
        self.pg.mixer.music.unpause()

    def stop(self):
        self.pg.mixer.music.stop()

    def busy(self):
        return self.pg.mixer.music.get_busy()

    def set_volume(self, v):
        self.pg.mixer.music.set_volume(max(0.0, min(1.0, v)))

    def close(self):
        try:
            self.pg.mixer.music.stop()
            self.pg.mixer.quit()
        except Exception:
            pass


# --------------------------------------------------------------------------
# Window
# --------------------------------------------------------------------------
class Bar:
    """A small clickable / draggable bar (used for seeking and volume)."""

    PAD = 7

    def __init__(self, parent, height, on_drag=None, on_commit=None, width=None):
        import tkinter as tk

        kw = {"width": width} if width else {}
        self.c = tk.Canvas(parent, height=height, bg=BAR, highlightthickness=0,
                           cursor="hand2", **kw)
        self.height = height
        self.frac = 0.0
        self.dragging = False
        self.on_drag = on_drag
        self.on_commit = on_commit
        self.c.bind("<Configure>", lambda e: self.draw())
        self.c.bind("<Button-1>", self._down)
        self.c.bind("<B1-Motion>", self._move)
        self.c.bind("<ButtonRelease-1>", self._up)

    def _frac_at(self, x):
        w = max(1, self.c.winfo_width() - 2 * self.PAD)
        return min(1.0, max(0.0, (x - self.PAD) / w))

    def _down(self, e):
        self.dragging = True
        self.frac = self._frac_at(e.x)
        self.draw()
        if self.on_drag:
            self.on_drag(self.frac)

    def _move(self, e):
        if self.dragging:
            self.frac = self._frac_at(e.x)
            self.draw()
            if self.on_drag:
                self.on_drag(self.frac)

    def _up(self, e):
        if self.dragging:
            self.dragging = False
            self.frac = self._frac_at(e.x)
            self.draw()
            if self.on_commit:
                self.on_commit(self.frac)

    def set(self, frac):
        if not self.dragging:
            self.frac = min(1.0, max(0.0, frac))
            self.draw()

    def draw(self):
        c = self.c
        w = c.winfo_width()
        mid = self.height // 2
        x = self.PAD + self.frac * max(0, w - 2 * self.PAD)
        c.delete("all")
        c.create_rectangle(self.PAD, mid - 2, max(self.PAD, w - self.PAD), mid + 2,
                           fill=FIELD, width=0)
        c.create_rectangle(self.PAD, mid - 2, x, mid + 2, fill=ACCENT, width=0)
        c.create_oval(x - 5, mid - 5, x + 5, mid + 5, fill=FG, width=0)


class IconButton:
    """A round play/pause button or a prev/next arrow, drawn on a small canvas."""

    def __init__(self, parent, kind, size, command):
        import tkinter as tk

        self.c = tk.Canvas(parent, width=size, height=size, bg=BAR,
                           highlightthickness=0, cursor="hand2")
        self.kind = kind
        self.size = size
        self.hover = False
        self.c.bind("<Button-1>", lambda e: command())
        self.c.bind("<Enter>", lambda e: self._hover(True))
        self.c.bind("<Leave>", lambda e: self._hover(False))
        self.draw()

    def _hover(self, on):
        self.hover = on
        self.draw()

    def set_kind(self, kind):
        if kind != self.kind:
            self.kind = kind
            self.draw()

    def draw(self):
        c, s, k = self.c, self.size, self.kind
        col = FG if self.hover else MUTED
        c.delete("all")
        if k in ("play", "pause"):
            c.create_oval(2, 2, s - 2, s - 2, fill=ACCENT if self.hover else FG, width=0)
            if k == "play":
                c.create_polygon(s * 0.41, s * 0.30, s * 0.41, s * 0.70, s * 0.72, s * 0.50,
                                 fill=BAR, width=0)
            else:
                c.create_rectangle(s * 0.35, s * 0.30, s * 0.46, s * 0.70, fill=BAR, width=0)
                c.create_rectangle(s * 0.54, s * 0.30, s * 0.65, s * 0.70, fill=BAR, width=0)
        elif k == "next":
            c.create_polygon(s * 0.26, s * 0.28, s * 0.26, s * 0.72, s * 0.62, s * 0.50,
                             fill=col, width=0)
            c.create_rectangle(s * 0.66, s * 0.28, s * 0.74, s * 0.72, fill=col, width=0)
        else:  # prev
            c.create_polygon(s * 0.74, s * 0.28, s * 0.74, s * 0.72, s * 0.38, s * 0.50,
                             fill=col, width=0)
            c.create_rectangle(s * 0.26, s * 0.28, s * 0.34, s * 0.72, fill=col, width=0)


class App:
    def __init__(self, core, audio):
        import tkinter as tk
        import tkinter.font as tkfont
        from tkinter import filedialog, messagebox, simpledialog, ttk

        self.tk, self.ttk, self.tkfont = tk, ttk, tkfont
        self.fd, self.mb, self.sd = filedialog, messagebox, simpledialog
        self.core = core
        self.audio = audio
        self.clock = Clock()

        self.loaded = False      # a track is loaded (playing or paused)
        self.paused = False
        self.started_at = 0.0
        self.length = 0.0
        self.view = None         # None = library, else playlist name
        self.view_paths = []
        self.nav_names = []
        self._search_job = None
        self._status_job = None
        self._time_text = ("", "")
        self._hover = ""
        self._dl_q = queue.Queue()
        self._dl_busy = False

        self.root = tk.Tk()
        self._build()
        self.audio.set_volume(self.core.volume)
        self.vol.set(self.core.volume)
        self._refresh_nav()
        self._refresh_list()
        self._refresh_buttons()
        if not self.core.library:
            self.status("Welcome! Click “Add folder” to load your music.", 20000)

    # ---- building the window ---------------------------------------------
    def _px(self, n):
        return int(n * getattr(self, "sc", 1.0))

    def _button(self, parent, text, command, bg, width=None, anchor="center"):
        tk = self.tk
        b = tk.Label(parent, text=text, bg=bg, fg=FG, font=self.f_norm,
                     padx=10, pady=6, cursor="hand2", anchor=anchor)
        if width:
            b.configure(width=width)
        b.bind("<Button-1>", lambda e: command())
        b.bind("<Enter>", lambda e: b.configure(bg=HOVER))
        b.bind("<Leave>", lambda e: b.configure(bg=bg))
        return b

    def _build(self):
        tk, ttk, tkfont = self.tk, self.ttk, self.tkfont
        root = self.root
        try:  # scale pixel sizes on high-DPI screens
            self.sc = max(1.0, float(root.winfo_fpixels("1i")) / 96.0)
        except Exception:
            self.sc = 1.0
        px = self._px
        root.title(APP_NAME)
        root.geometry("%dx%d" % (px(980), px(620)))
        root.minsize(px(780), px(480))
        root.configure(bg=BG)

        fam = tkfont.nametofont("TkDefaultFont").actual("family")
        self.f_norm = tkfont.Font(family=fam, size=10)
        self.f_bold = tkfont.Font(family=fam, size=10, weight="bold")
        self.f_title = tkfont.Font(family=fam, size=18, weight="bold")
        self.f_big = tkfont.Font(family=fam, size=22, weight="bold")
        self.f_small = tkfont.Font(family=fam, size=9)

        root.grid_rowconfigure(0, weight=1)
        root.grid_columnconfigure(1, weight=1)

        # sidebar
        side = tk.Frame(root, bg=SIDE, width=px(210))
        side.grid(row=0, column=0, sticky="ns")
        side.pack_propagate(False)
        tk.Label(side, text=APP_NAME, bg=SIDE, fg=ACCENT, font=self.f_title
                 ).pack(anchor="w", padx=16, pady=(16, 10))
        self._button(side, "+  Add folder", self.add_folder, SIDE, anchor="w"
                     ).pack(fill="x", padx=8, pady=1)
        self._button(side, "+  Add files", self.add_files, SIDE, anchor="w"
                     ).pack(fill="x", padx=8, pady=1)
        self._button(side, "+  Add from link", self.add_link, SIDE, anchor="w"
                     ).pack(fill="x", padx=8, pady=1)
        tk.Frame(side, bg=FIELD, height=1).pack(fill="x", padx=16, pady=(14, 0))
        tk.Label(side, text="YOUR MUSIC", bg=SIDE, fg=MUTED, font=self.f_small
                 ).pack(anchor="w", padx=16, pady=(12, 4))
        self._button(side, "Delete playlist", self.delete_playlist, SIDE, anchor="w"
                     ).pack(side="bottom", fill="x", padx=8, pady=(0, 8))
        self._button(side, "New playlist", self.new_playlist, SIDE, anchor="w"
                     ).pack(side="bottom", fill="x", padx=8, pady=1)
        self.nav = tk.Listbox(side, bg=SIDE, fg=FG, selectbackground=NAV_SEL,
                              selectforeground=ACCENT, activestyle="none",
                              highlightthickness=0, borderwidth=0,
                              exportselection=False, font=self.f_bold)
        self.nav.pack(fill="both", expand=True, padx=8)
        self.nav.bind("<<ListboxSelect>>", self._on_nav)
        self.nav.bind("<space>", self._key_space)

        # main area
        main = tk.Frame(root, bg=PANEL)
        main.grid(row=0, column=1, sticky="nsew")
        main.grid_rowconfigure(1, weight=1)
        main.grid_columnconfigure(0, weight=1)

        head = tk.Frame(main, bg=PANEL)
        head.grid(row=0, column=0, columnspan=2, sticky="ew", padx=20, pady=(18, 10))
        titles = tk.Frame(head, bg=PANEL)
        titles.pack(side="left")
        self.title_var = tk.StringVar()
        self.sub_var = tk.StringVar()
        tk.Label(titles, textvariable=self.title_var, bg=PANEL, fg=FG,
                 font=self.f_big, anchor="w").pack(anchor="w")
        tk.Label(titles, textvariable=self.sub_var, bg=PANEL, fg=MUTED,
                 font=self.f_small, anchor="w").pack(anchor="w")
        self.search_var = tk.StringVar()
        self.search = tk.Entry(head, textvariable=self.search_var, bg=FIELD, fg=FG,
                               insertbackground=FG, relief="flat",
                               font=self.f_norm, width=28)
        self.search.pack(side="right", ipady=5)
        tk.Label(head, text="Search", bg=PANEL, fg=MUTED, font=self.f_small
                 ).pack(side="right", padx=8)
        self.search_var.trace_add("write", self._on_search)

        st = ttk.Style(root)
        st.theme_use("clam")
        st.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                     foreground=FG, borderwidth=0, rowheight=px(32), font=self.f_norm)
        st.map("Treeview", background=[("selected", SEL)],
               foreground=[("selected", FG)])
        st.configure("Treeview.Heading", background=BG, foreground=MUTED,
                     relief="flat", borderwidth=0, font=self.f_small)
        st.map("Treeview.Heading", background=[("active", BG)])
        st.configure("Vertical.TScrollbar", background=FIELD, troughcolor=PANEL,
                     borderwidth=0, arrowcolor=MUTED)

        self.tree = ttk.Treeview(main, columns=("n", "title", "artist", "time"),
                                 show="headings", selectmode="extended")
        for col, text, width, anchor, stretch in (
            ("n", "#", 44, "e", False),
            ("title", "Title", 340, "w", True),
            ("artist", "Artist", 200, "w", True),
            ("time", "Time", 70, "e", False),
        ):
            self.tree.heading(col, text=text, anchor=anchor)
            self.tree.column(col, width=px(width), anchor=anchor, stretch=stretch)
        self.tree.tag_configure("hover", background=HOVER)
        self.tree.tag_configure("playing", foreground=ACCENT)
        sb = ttk.Scrollbar(main, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=1, column=0, sticky="nsew", padx=(20, 0))
        sb.grid(row=1, column=1, sticky="ns")
        self.tree.bind("<Motion>", self._on_hover)
        self.tree.bind("<Leave>", lambda e: self._on_hover(None))
        self.tree.bind("<Double-1>", self._on_double)
        self.tree.bind("<Return>", self._on_enter)
        self.tree.bind("<Delete>", lambda e: self._remove_selected())
        self.tree.bind("<space>", self._key_space)
        self.tree.bind("<Button-3>", self._popup)
        if sys.platform == "darwin":
            self.tree.bind("<Button-2>", self._popup)
            self.tree.bind("<Control-Button-1>", self._popup)

        self.status_var = tk.StringVar()
        tk.Label(main, textvariable=self.status_var, bg=PANEL, fg=MUTED,
                 font=self.f_small, anchor="w").grid(
            row=2, column=0, columnspan=2, sticky="ew", padx=16, pady=6)

        # bottom player bar
        bar = tk.Frame(root, bg=BAR, height=px(92))
        bar.grid(row=1, column=0, columnspan=2, sticky="ew")
        bar.grid_propagate(False)
        bar.grid_columnconfigure(1, weight=1)
        bar.grid_rowconfigure(0, weight=1)

        left = tk.Frame(bar, bg=BAR, width=px(300))
        left.grid(row=0, column=0, sticky="nsw", padx=16)
        left.pack_propagate(False)
        self.art_size = px(60)
        self.art = tk.Canvas(left, width=self.art_size, height=self.art_size, bg=BAR,
                             highlightthickness=0)
        self.art.pack(side="left")
        inner = tk.Frame(left, bg=BAR)
        inner.pack(side="left", padx=(12, 0))
        self.np_title = tk.Label(inner, text="Nothing playing", bg=BAR, fg=FG,
                                 font=self.f_bold, anchor="w")
        self.np_title.pack(anchor="w")
        self.np_artist = tk.Label(inner, text="", bg=BAR, fg=MUTED,
                                  font=self.f_small, anchor="w")
        self.np_artist.pack(anchor="w")
        self._set_art("")

        mid = tk.Frame(bar, bg=BAR)
        mid.grid(row=0, column=1, sticky="ew", padx=10)
        row = tk.Frame(mid, bg=BAR)
        row.pack(pady=(10, 2))
        self.b_shuffle = self._button(row, "Shuffle", self.toggle_shuffle, BAR, width=8)
        self.b_prev = IconButton(row, "prev", px(34), self.prev_track)
        self.b_play = IconButton(row, "play", px(40), self.toggle_play)
        self.b_next = IconButton(row, "next", px(34), self.next_track)
        self.b_repeat = self._button(row, "Repeat", self.cycle_repeat, BAR, width=11)
        self.b_shuffle.pack(side="left", padx=6)
        self.b_prev.c.pack(side="left", padx=4)
        self.b_play.c.pack(side="left", padx=6)
        self.b_next.c.pack(side="left", padx=4)
        self.b_repeat.pack(side="left", padx=6)
        srow = tk.Frame(mid, bg=BAR)
        srow.pack(fill="x")
        self.t_cur = tk.Label(srow, text="0:00", width=6, bg=BAR, fg=MUTED,
                              font=self.f_small)
        self.t_cur.pack(side="left")
        self.t_tot = tk.Label(srow, text="0:00", width=6, bg=BAR, fg=MUTED,
                              font=self.f_small)
        self.t_tot.pack(side="right")
        self.seek = Bar(srow, px(18), on_drag=self._seek_drag, on_commit=self._seek_commit)
        self.seek.c.pack(side="left", fill="x", expand=True)

        right = tk.Frame(bar, bg=BAR, width=px(200))
        right.grid(row=0, column=2, sticky="nse", padx=16)
        right.pack_propagate(False)
        tk.Label(right, text="Volume", bg=BAR, fg=MUTED, font=self.f_small
                 ).pack(side="left")
        self.vol = Bar(right, px(18), on_drag=self._vol_drag, on_commit=self._vol_commit,
                       width=px(120))
        self.vol.c.pack(side="left", padx=8)

        # keyboard
        root.bind("<space>", self._key_space)
        root.bind("<Left>", lambda e: self._key_seek(-5))
        root.bind("<Right>", lambda e: self._key_seek(5))
        root.bind("<Control-Left>", lambda e: self.prev_track())
        root.bind("<Control-Right>", lambda e: self.next_track())
        root.bind("<Control-Up>", lambda e: self._key_volume(0.05))
        root.bind("<Control-Down>", lambda e: self._key_volume(-0.05))
        root.bind("<Control-f>", lambda e: self.search.focus_set())
        root.bind("<Control-l>", lambda e: self.add_link())
        self.search.bind("<Escape>", lambda e: (self.search_var.set(""),
                                                self.tree.focus_set()))
        root.protocol("WM_DELETE_WINDOW", self._close)

    # ---- small UI helpers ---------------------------------------------------
    def status(self, text, ms=6000):
        self.status_var.set(text)
        if self._status_job:
            self.root.after_cancel(self._status_job)
        self._status_job = self.root.after(ms, lambda: self.status_var.set(""))

    def _typing(self):
        try:
            return isinstance(self.root.focus_get(), self.tk.Entry)
        except Exception:
            return False

    def _refresh_buttons(self):
        self.b_shuffle.configure(fg=ACCENT if self.core.shuffle else FG)
        names = {"off": "Repeat", "all": "Repeat all", "one": "Repeat 1"}
        self.b_repeat.configure(text=names[self.core.repeat],
                                fg=FG if self.core.repeat == "off" else ACCENT)
        self.b_play.set_kind("pause" if (self.loaded and not self.paused) else "play")

    def _refresh_nav(self):
        if self.view is not None and self.view not in self.core.playlists:
            self.view = None
        self.nav.delete(0, "end")
        self.nav.insert("end", "  Library")
        self.nav_names = list(self.core.playlists)
        for n in self.nav_names:
            self.nav.insert("end", "  " + n)
        idx = 0 if self.view is None else self.nav_names.index(self.view) + 1
        self.nav.selection_clear(0, "end")
        self.nav.selection_set(idx)

    def _refresh_list(self):
        self.view_paths = self.core.tracks_for(self.view, self.search_var.get())
        self.tree.delete(*self.tree.get_children())
        self._hover = ""
        cur = self.core.current() if self.loaded else None
        for i, p in enumerate(self.view_paths):
            m = self.core.info(p)
            t = fmt_time(m["length"]) if m["length"] > 0 else "-"
            self.tree.insert("", "end", iid=str(i),
                             values=(i + 1, m["title"], m["artist"], t),
                             tags=("playing",) if p == cur else ())
        name = "Library" if self.view is None else self.view
        n = len(self.view_paths)
        self.title_var.set(shorten(name, 28))
        self.sub_var.set("%d track%s" % (n, "" if n == 1 else "s"))

    def _tags_for(self, iid):
        i = int(iid)
        tags = []
        if (self.loaded and 0 <= i < len(self.view_paths)
                and self.view_paths[i] == self.core.current()):
            tags.append("playing")
        if iid == self._hover:
            tags.append("hover")
        return tuple(tags)

    def _mark_playing(self):
        for iid in self.tree.get_children():
            self.tree.item(iid, tags=self._tags_for(iid))

    def _on_hover(self, event):
        iid = self.tree.identify_row(event.y) if event is not None else ""
        if iid == self._hover:
            return
        old, self._hover = self._hover, iid
        for x in (old, iid):
            if x:
                self.tree.item(x, tags=self._tags_for(x))

    def _set_art(self, title):
        c, s = self.art, self.art_size
        c.delete("all")
        c.create_rectangle(0, 0, s, s, fill=art_color(title) if title else FIELD, width=0)
        if title:
            c.create_text(s // 2, s // 2, text=title[:1].upper(), fill=FG, font=self.f_title)

    def _selected_paths(self):
        out = []
        for iid in self.tree.selection():
            i = int(iid)
            if 0 <= i < len(self.view_paths):
                out.append(self.view_paths[i])
        return out

    # ---- events: list / sidebar -------------------------------------------
    def _on_nav(self, _event=None):
        sel = self.nav.curselection()
        if not sel:
            return
        idx = sel[0]
        if idx == 0:
            self.view = None
        elif idx - 1 < len(self.nav_names):
            self.view = self.nav_names[idx - 1]
        self._refresh_list()

    def _on_search(self, *_args):
        if self._search_job:
            self.root.after_cancel(self._search_job)
        self._search_job = self.root.after(150, self._refresh_list)

    def _on_double(self, event):
        row = self.tree.identify_row(event.y)
        if row:
            self._play_from_view(int(row))

    def _on_enter(self, _event=None):
        sel = self.tree.selection()
        if sel:
            self._play_from_view(int(sel[0]))
        return "break"

    def _popup(self, event):
        tk = self.tk
        row = self.tree.identify_row(event.y)
        if not row:
            return
        if row not in self.tree.selection():
            self.tree.selection_set(row)
        style = dict(tearoff=0, bg=FIELD, fg=FG, activebackground=SEL,
                     activeforeground=FG, borderwidth=0)
        m = tk.Menu(self.root, **style)
        m.add_command(label="Play", command=lambda: self._play_from_view(int(row)))
        names = list(self.core.playlists)
        if names:
            sub = tk.Menu(m, **style)
            for n in names:
                sub.add_command(label=n, command=lambda n=n: self._add_selected_to(n))
            m.add_cascade(label="Add to playlist", menu=sub)
        else:
            m.add_command(label="Add to playlist (make one first)", state="disabled")
        m.add_command(
            label="Remove from library" if self.view is None else "Remove from this playlist",
            command=self._remove_selected)
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def _add_selected_to(self, name):
        paths = self._selected_paths()
        n = self.core.add_to_playlist(name, paths)
        if n:
            self.status("Added %d track%s to %s" % (n, "" if n == 1 else "s", name))
        else:
            self.status("Already in %s" % name)

    def _remove_selected(self):
        paths = self._selected_paths()
        if not paths:
            return
        if self.view is None:
            if not self.mb.askyesno(
                    APP_NAME,
                    "Remove %d track(s) from your library and playlists?\n"
                    "The files on your computer are NOT deleted." % len(paths)):
                return
            self.core.remove_from_library(paths)
        else:
            self.core.remove_from_playlist(self.view, paths)
        self._refresh_list()

    # ---- library / playlist actions ---------------------------------------
    def _add(self, paths):
        def progress(done, total):
            self.status_var.set("Reading song info... %d / %d" % (done, total))
            self.root.update_idletasks()

        n = self.core.add_paths(paths, progress)
        self._refresh_list()
        if n:
            self.status("Added %d song%s" % (n, "" if n == 1 else "s"))
        else:
            self.status("No new songs found (mp3, ogg, wav, flac)")

    def add_folder(self):
        folder = self.fd.askdirectory(title="Choose your music folder")
        if folder:
            self.status_var.set("Scanning folder...")
            self.root.update_idletasks()
            self._add(self.core.scan_folder(folder))

    def add_files(self):
        files = self.fd.askopenfilenames(
            title="Choose songs",
            filetypes=[("Audio", "*.mp3 *.ogg *.wav *.flac"), ("All files", "*.*")])
        if files:
            self._add(files)

    def add_link(self):
        if self._dl_busy:
            self.status("A download is already running.")
            return
        url = self.sd.askstring(
            "Add from link",
            "Paste a direct link to an audio file (.mp3 .ogg .wav .flac):",
            parent=self.root)
        if not url or not url.strip():
            return
        ok, result = check_link(url)
        if not ok:
            self.mb.showinfo(APP_NAME, result)
            return
        self._dl_busy = True
        self.status_var.set("Downloading...")

        def work():
            try:
                path = download_audio(
                    result, DOWNLOAD_DIR,
                    lambda done, total: self._dl_q.put(("progress", done, total)))
                self._dl_q.put(("done", path))
            except DownloadError as e:
                self._dl_q.put(("error", str(e)))
            except Exception as e:
                self._dl_q.put(("error", "Download failed (%s)." % e))

        threading.Thread(target=work, daemon=True).start()

    def _poll_downloads(self):
        while True:
            try:
                item = self._dl_q.get_nowait()
            except queue.Empty:
                return
            if item[0] == "progress":
                done, total = item[1], item[2]
                if total > 0:
                    text = "Downloading... %d%%" % min(100, done * 100 // total)
                else:
                    text = "Downloading... %.1f MB" % (done / 1048576.0)
                self.status_var.set(text)
            elif item[0] == "done":
                self._dl_busy = False
                self._add([item[1]])
                self.status("Saved to %s" % os.path.dirname(item[1]), 8000)
            else:
                self._dl_busy = False
                self.status_var.set("")
                self.mb.showerror(APP_NAME, item[1])

    def new_playlist(self):
        name = self.sd.askstring("New playlist", "Playlist name:", parent=self.root)
        if name is None:
            return
        if self.core.create_playlist(name):
            self.view = name.strip()
            self._refresh_nav()
            self._refresh_list()
        else:
            self.mb.showinfo(APP_NAME, "That name is empty or already used.")

    def delete_playlist(self):
        if self.view is None:
            self.status("Select a playlist first (the Library can't be deleted).")
            return
        if self.mb.askyesno(APP_NAME, "Delete playlist “%s”?\n"
                                      "Your songs stay in the library." % self.view):
            self.core.delete_playlist(self.view)
            self.view = None
            self._refresh_nav()
            self._refresh_list()

    # ---- playback -----------------------------------------------------------
    def _play_from_view(self, index):
        path = self.core.start(self.view_paths, index)
        if path:
            self._play_path(path)

    def _play_path(self, path, start=0.0):
        tries = 0
        limit = len(self.core.queue) + 1
        while path is not None and tries <= limit:
            try:
                actual = self.audio.play(path, start)
            except Exception as e:  # unreadable / missing / unsupported file
                tries += 1
                self.status("Skipped “%s”: %s" % (
                    shorten(self.core.info(path)["title"], 40), shorten(e, 60)))
                path = self.core.advance(auto=False)
                start = 0.0
                continue
            m = self.core.info(path)
            self.clock.start(actual)
            self.started_at = time.monotonic()
            self.loaded = True
            self.paused = False
            self.length = m["length"]
            self.np_title.configure(text=shorten(m["title"], 26))
            self.np_artist.configure(text=shorten(m["artist"], 32))
            self._set_art(m["title"])
            self.t_tot.configure(text=fmt_time(self.length) if self.length > 0 else "--:--")
            self._time_text = ("", "")
            self._refresh_buttons()
            self._mark_playing()
            return
        self._stop_all()
        self.status("Nothing playable in this list.")

    def _stop_all(self):
        try:
            self.audio.stop()
        except Exception:
            pass
        self.clock.stop()
        self.loaded = False
        self.paused = False
        self.length = 0.0
        self.np_title.configure(text="Nothing playing")
        self.np_artist.configure(text="")
        self._set_art("")
        self.t_cur.configure(text="0:00")
        self.t_tot.configure(text="0:00")
        self.seek.set(0.0)
        self._refresh_buttons()
        self._mark_playing()

    def toggle_play(self):
        if not self.loaded:
            sel = self.tree.selection()
            if sel:
                self._play_from_view(int(sel[0]))
            elif self.view_paths:
                self._play_from_view(0)
            return
        if self.paused:
            self.audio.resume()
            self.clock.resume()
            self.paused = False
        else:
            self.audio.pause()
            self.clock.pause()
            self.paused = True
        self._refresh_buttons()

    def next_track(self):
        if self.core.order:
            self._play_path(self.core.advance(auto=False))

    def prev_track(self):
        if not self.core.order:
            return
        if self.loaded and self.clock.position() > 3:
            self._seek_to(0.0)
            return
        self._play_path(self.core.previous())

    def toggle_shuffle(self):
        self.core.toggle_shuffle()
        self._refresh_buttons()

    def cycle_repeat(self):
        self.core.cycle_repeat()
        self._refresh_buttons()

    def _seek_to(self, sec):
        path = self.core.current()
        if not self.loaded or path is None:
            return
        was_paused = self.paused
        try:
            actual = self.audio.play(path, sec)
        except Exception as e:
            self.status("Can't seek: %s" % shorten(e, 60))
            return
        self.clock.start(actual)
        self.started_at = time.monotonic()
        if was_paused:
            self.audio.pause()
            self.clock.pause()

    def _seek_drag(self, frac):
        if self.length > 0:
            self.t_cur.configure(text=fmt_time(frac * self.length))

    def _seek_commit(self, frac):
        if self.loaded and self.length > 0:
            self._seek_to(min(frac * self.length, max(0.0, self.length - 0.5)))

    def _key_seek(self, delta):
        if self._typing() or not self.loaded or self.length <= 0:
            return
        target = self.clock.position() + delta
        self._seek_to(min(max(0.0, target), max(0.0, self.length - 0.5)))

    def _key_space(self, _event=None):
        if self._typing():
            return None
        self.toggle_play()
        return "break"

    def _vol_drag(self, frac):
        self.core.volume = frac
        self.audio.set_volume(frac)

    def _vol_commit(self, frac):
        self._vol_drag(frac)
        self.core.save()

    def _key_volume(self, delta):
        v = min(1.0, max(0.0, self.core.volume + delta))
        self.vol.set(v)
        self._vol_commit(v)

    # ---- timer: updates the clock, detects the end of a song ------------------
    def _tick(self):
        try:
            self._poll_downloads()
            self._update()
        except Exception as e:  # never let the timer die
            self.status("Internal error: %s" % shorten(e, 80))
        self.root.after(250, self._tick)

    def _update(self):
        if not self.loaded or self.paused:
            return
        if time.monotonic() - self.started_at > 0.6 and not self.audio.busy():
            self._on_end()
            return
        pos = self.clock.position()
        if self.length > 0:
            pos = min(pos, self.length)
        text = (fmt_time(pos), self.t_tot.cget("text"))
        if text != self._time_text:
            self._time_text = text
            if not self.seek.dragging:
                self.t_cur.configure(text=text[0])
        if not self.seek.dragging:
            self.seek.set(pos / self.length if self.length > 0 else 0.0)

    def _on_end(self):
        nxt = self.core.advance(auto=True)
        if nxt is None:
            self._stop_all()
        else:
            self._play_path(nxt)

    # ---- run / close -------------------------------------------------------------
    def run(self):
        self.root.after(250, self._tick)
        self.root.mainloop()

    def _close(self):
        try:
            self.core.save()
        finally:
            self.audio.close()
            self.root.destroy()


# --------------------------------------------------------------------------
def fatal(message):
    try:
        import tkinter as tk
        from tkinter import messagebox

        r = tk.Tk()
        r.withdraw()
        messagebox.showerror(APP_NAME, message)
        r.destroy()
    except Exception:
        print(message)
    sys.exit(1)


def main():
    try:
        import tkinter  # noqa: F401
    except ImportError:
        fatal("tkinter is missing.\nOn Ubuntu/Debian run:  sudo apt install python3-tk")
    if sys.platform == "win32":  # sharper text on high-DPI screens
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    try:
        audio = Audio()
    except ImportError:
        fatal("The audio library is missing.\nRun:  pip install pygame-ce mutagen")
    except Exception as e:
        fatal("Could not open your audio device:\n%s" % e)
    App(Core(), audio).run()


if __name__ == "__main__":
    main()
